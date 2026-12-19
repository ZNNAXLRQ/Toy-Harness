import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import wraps
from pathlib import Path
from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import OpenAI

from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.tools.builtin import BuiltinTools
from app.tools.registry import create_builtin_registry
from app.web import runtime
from app.web.api import create_app
from app.web.subagents import DELEGATE_SCHEMA, DELEGATE_TOOL


def client_for(workspace, factory=None, *, offline=True, subagent_factory=None,
               provider_env_file=None):
    # Isolate offline=False tests from any real local .env in the checkout root.
    if not offline and provider_env_file is None:
        ws = Path(workspace)
        provider_env_file = ws.parent / f".{ws.name}-provider.env"
    return TestClient(create_app(workspace, offline=offline, fake_provider_factory=factory,
                                 fake_subagent_factory=subagent_factory,
                                 provider_env_file=provider_env_file),
                      base_url="http://127.0.0.1:8080")


def tool_call(name, arguments, call_id="call-1"):
    return ToolCall(call_id, name, json.dumps(arguments))


def wait_until(predicate, *, timeout=10.0, message="condition"):
    """Poll a process-local Web state until it converges (tests only)."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {message}")


def test_static_runtime_and_registry_directory(tmp_path):
    with client_for(tmp_path) as client:
        response = client.get("/")
        assert response.history[0].headers["location"] == "/html/index.html?mode=web"
        assert response.status_code == 200 and "../js/app.js" in response.text
        for resource in ("/html/sidebar.html", "/css/index.css", "/js/app.js"):
            assert client.get(resource).status_code == 200
        for resource in ("/README.md", "/.env", "/static/html/index.html", "/html/../README.md"):
            assert client.get(resource).status_code == 404
        runtime_info = client.get("/api/runtime").json()
        assert runtime_info["provider_mode"] == "offline"
        capabilities = runtime_info["capabilities"]
        assert {key: capabilities[key] for key in (
            "single_turn", "tool_policy", "event_delivery", "session_resume", "approval_queue",
            "approval_resume", "audit", "subagents", "subagent_write", "subagent_background",
            "model_profiles")} == {
            "single_turn": True, "tool_policy": "read_only",
            "event_delivery": "with_result", "session_resume": False,
            "approval_queue": True, "approval_resume": True, "audit": True,
            "subagents": True, "subagent_write": True, "subagent_background": True,
            "model_profiles": True,
        }
        assert [row["id"] for row in capabilities["permissions"]] == [
            "read_only", "workspace_write", "full_access"]
        assert capabilities["permissions"][0]["default"] is True
        assert capabilities["authorization"]["outside_workspace"] == "rejected"
        assert capabilities["authorization"]["extra_directories"] == []
        assert capabilities["attachments"]["max_files"] == 5
        assert capabilities["attachments"]["media_types"] == []
        tools = client.get("/api/tools").json()["tools"]
        base_schemas = create_builtin_registry(tmp_path).schemas
        assert [item["schema"] for item in tools] == base_schemas + [DELEGATE_SCHEMA]
        assert {item["schema"]["function"]["name"] for item in tools if item["enabled"]} == {
            "read_file", "list_files",
        }
        assert next(item for item in tools
                    if item["schema"]["function"]["name"] == DELEGATE_TOOL)["selectable"] is True
        # The catalog marks which tools a background subagent may actually receive.
        assert {item["schema"]["function"]["name"] for item in tools if item["delegatable"]} == {
            "read_file", "list_files", "write_file", "search_files",
        }


def test_workspace_explicit_creation_is_confined_to_root(tmp_path):
    with client_for(tmp_path) as client:
        def create(path):
            return client.post("/api/workspaces", json={"path": path, "create": True})

        assert client.post("/api/workspaces", json={"path": "Project"}).status_code == 422
        assert not (tmp_path / "Project").exists()
        for invalid in ("..", "../outside", str(tmp_path.parent), "nested/path", "x:bad"):
            assert create(invalid).status_code == 422
        added = create("Project")
        assert added.status_code == 200
        assert (tmp_path / "Project").is_dir()
        assert added.json()["workspace"]["name"] == "Project"
        assert create("Project").status_code == 409
        again = client.post("/api/workspaces", json={"path": "Project"})
        assert again.json()["workspace"]["id"] == added.json()["workspace"]["id"]


def test_workspace_registry_routes_register_rename_and_default(tmp_path):
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha.mkdir()
    beta.mkdir()
    outside = tmp_path.parent / "outside-workspace"
    outside.mkdir(exist_ok=True)

    with client_for(tmp_path) as client:
        launch = client.get("/api/workspaces").json()["workspaces"]
        assert [row["path"] for row in launch] == [str(tmp_path.resolve())]
        assert launch[0]["default"] is False

        created = client.post("/api/workspaces",
                              json={"path": "alpha", "name": "Alpha workspace"})
        assert created.status_code == 200
        alpha_row = created.json()["workspace"]
        assert alpha_row["path"] == str(alpha.resolve())
        assert alpha_row["name"] == "Alpha workspace"
        assert alpha_row["default"] is False
        assert alpha_row["available"] is True
        # Registering the same canonical directory is idempotent.
        again = client.post("/api/workspaces", json={"path": "alpha"})
        assert again.status_code == 200
        assert again.json()["workspace"]["id"] == alpha_row["id"]
        assert again.json()["workspace"]["name"] == "Alpha workspace"
        beta_row = client.post("/api/workspaces",
                               json={"path": "beta", "name": "Beta"}).json()["workspace"]

        renamed = client.patch(f"/api/workspaces/{alpha_row['id']}",
                               json={"name": "  Alpha renamed  "})
        assert renamed.status_code == 200
        assert renamed.json()["workspace"]["name"] == "Alpha renamed"
        assert client.patch(f"/api/workspaces/{alpha_row['id']}",
                            json={"name": "   "}).status_code == 422
        assert client.patch("/api/workspaces/missing",
                            json={"name": "n" }).status_code == 404

        assert client.post("/api/workspaces", json={"path": "../outside"}).status_code == 422
        assert client.post("/api/workspaces", json={"path": str(outside)}).status_code == 422
        assert client.post("/api/workspaces", json={"path": "missing"}).status_code == 422

        selected = client.post(f"/api/workspaces/{alpha_row['id']}/default", json={})
        assert selected.status_code == 200
        assert selected.json()["workspace"]["default"] is True
        listing = {row["id"]: row for row in
                   client.get("/api/workspaces").json()["workspaces"]}
        assert listing[alpha_row["id"]]["default"] is True
        assert listing[beta_row["id"]]["default"] is False

        # The default is real: a new session without an explicit workspace id
        # is created in the registered default directory.
        run = client.post("/api/runs", json={
            "prompt": "default workspace run", "session_id": "default-run",
            "tools": []}).json()
        assert run["result"]["success"] is True
        detail = client.get("/api/sessions/default-run").json()
        assert detail["session"]["cwd"] == str(alpha.resolve())
        assert detail["session"]["workspace_id"] == alpha_row["id"]
        # An explicit workspace still wins over the default.
        explicit = client.post("/api/runs", json={
            "prompt": "beta workspace run", "session_id": "beta-run",
            "workspace_id": beta_row["id"], "tools": []}).json()
        assert explicit["result"]["success"] is True
        assert client.get("/api/sessions/beta-run").json()["session"]["cwd"] == str(
            beta.resolve())
        grouped = {row["id"]: [item["id"] for item in row["sessions"]]
                   for row in client.get("/api/workspaces").json()["workspaces"]}
        assert grouped[alpha_row["id"]] == ["default-run"]
        assert grouped[beta_row["id"]] == ["beta-run"]

        cleared = client.delete(f"/api/workspaces/{alpha_row['id']}/default")
        assert cleared.status_code == 200
        assert cleared.json()["cleared"] is True
        assert cleared.json()["default_workspace"] is None
        assert client.delete("/api/workspaces/missing/default").status_code == 404
        # Idempotent for an existing non-default row.
        assert client.delete(f"/api/workspaces/{alpha_row['id']}/default").json()[
            "cleared"] is False
        assert client.get("/api/sessions").json()["sessions"][0]["workspace_id"]


def test_session_queries_use_the_real_history_contract(tmp_path):
    with client_for(tmp_path) as client:
        listed = client.get("/api/sessions")
        assert listed.status_code == 200 and listed.json() == {"sessions": []}
        assert listed.headers["cache-control"] == "no-store"
        assert client.get("/api/sessions/search?query=hello&scope=workspace").json() == {
            "results": []}
        for path in ("/api/sessions/session-1", "/api/sessions/session-1/messages",
                     "/api/sessions/session-1/tool-calls",
                     "/api/sessions/session-1/approvals?pending=1",
                     "/api/sessions/session-1/events/history"):
            response = client.get(path)
            assert response.status_code == 404
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {"error": "not_found"}


def test_read_tool_through_actual_agent_and_safe_event_projection(tmp_path, monkeypatch):
    secret = "provider-key-for-testing"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("BASE_URL", "https://provider.invalid/endpoint")
    (tmp_path / "hello.txt").write_text(f"hello from disk: {secret}", encoding="utf-8")
    provider = FakeProvider([
        ModelResponse(content="private intermediary", reasoning_content="private reasoning",
                      tool_calls=[tool_call("read_file", {"file_path": "hello.txt"})], tokens=3),
        ModelResponse(content=f"Done: {secret}\n{runtime.WEB_PROMPT}\nhttps://provider.invalid/endpoint",
                      tokens=7),
    ])
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={"prompt": f"Read hello.txt {secret}"},
                               headers={"Origin": "http://127.0.0.1:8080", "Sec-Fetch-Site": "same-origin"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result, events = (response.json()[field] for field in ("result", "events"))
    assert result == {"run_id": result["run_id"], "success": True, "response": "Done: [REDACTED]\n[REDACTED]\n[REDACTED]",
                      "tokens": 10, "tool_calls": 1, "iterations": 2, "error": None}
    assert [event["kind"] for event in events] == [
        "user_query", "model_response", "tool_start", "tool_end", "model_response", "agent_end",
    ]
    assert [event["seq"] for event in events] == list(range(1, 7))
    assert {event["run_id"] for event in events} == {result["run_id"]}
    assert events[3]["name"] == "read_file" and events[3]["status"] == "success"
    assert json.loads(provider.requests[1]["messages"][-1]["content"])["result"] == "hello from disk: [REDACTED]"
    assert {spec["function"]["name"] for spec in provider.requests[0]["tools"]} == {"read_file", "list_files"}
    for private in (secret, runtime.WEB_PROMPT, "provider.invalid", "hello.txt", "private intermediary",
                    "private reasoning", "messages", "raw_arguments", "hello from disk"):
        assert private not in response.text


def test_run_tool_selection_is_request_scoped_for_json_and_stream(tmp_path):
    json_provider = FakeProvider([ModelResponse(content="json done")])
    with client_for(tmp_path, lambda: json_provider) as client:
        response = client.post("/api/runs", json={"prompt": "hello", "tools": []})
    assert response.status_code == 200
    assert json_provider.requests[0]["tools"] == []

    stream_provider = FakeProvider([ModelResponse(content="stream done")])
    with client_for(tmp_path, lambda: stream_provider) as client:
        response = client.post("/api/runs/stream", json={"prompt": "hello", "tools": ["read_file"]})
    assert response.status_code == 200
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert frames[-1]["type"] == "result"
    assert {spec["function"]["name"] for spec in stream_provider.requests[0]["tools"]} == {"read_file"}


def test_stream_empty_tool_selection_denies_dispatch_and_preserves_registered_name(tmp_path):
    provider = FakeProvider([ModelResponse(tool_calls=[tool_call("read_file", {"file_path": "secret.txt"})])])
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs/stream", json={"prompt": "read", "tools": []})
    assert response.status_code == 200
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    result = frames[-1]["result"]
    assert result["error"] == "tool_denied"
    assert provider.requests[0]["tools"] == []
    assert any(event.get("name") == "read_file" for event in frames[-1]["events"])


@pytest.mark.parametrize("selected, expected", [
    (None, {"read_file", "list_files"}),
    (["read_file"], {"read_file"}),
    ([], set()),
])
def test_directory_query_uses_request_scoped_read_only_tools(tmp_path, selected, expected):
    provider = FakeProvider([ModelResponse(content="must not be called")])
    payload = {"prompt": "请列出本轮可用工具"}
    if selected is not None:
        payload["tools"] = selected
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs/stream", json=payload)
    assert response.status_code == 200
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert [frame["type"] for frame in frames] == ["event", "event", "result"]
    result = frames[-1]["result"]
    assert set(result["response"].split("：", 1)[1].split("、")) == expected if expected else result["response"].endswith("无")
    assert [event["kind"] for event in frames[-1]["events"]] == ["directory_query_start", "directory_query_end"]
    assert provider.requests == []


@pytest.mark.parametrize("prompt", [
    "请问本轮可用工具有哪些？",
    "你现在有什么可用工具？",
    "你有哪些可用工具",
])
@pytest.mark.parametrize("path", ["/api/runs", "/api/runs/stream"])
def test_natural_directory_questions_use_request_scoped_tools(tmp_path, prompt, path):
    provider = FakeProvider([ModelResponse(content="must not be called")])
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post(path, json={"prompt": prompt, "tools": ["read_file"]})
    assert response.status_code == 200
    if path.endswith("/stream"):
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        result = frames[-1]["result"]
        events = frames[-1]["events"]
    else:
        body = response.json()
        result, events = body["result"], body["events"]
    assert result["response"] == "本轮可用工具：read_file"
    assert [event["kind"] for event in events] == ["directory_query_start", "directory_query_end"]
    assert provider.requests == []


@pytest.mark.parametrize("selected", [["read_file"], []])
@pytest.mark.parametrize("path", ["/api/runs", "/api/runs/stream"])
def test_default_offline_provider_skips_disabled_scripted_tools(tmp_path, selected, path):
    with client_for(tmp_path) as client:
        response = client.post(path, json={"prompt": "Hello", "tools": selected})
    assert response.status_code == 200
    if path.endswith("/stream"):
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        result = frames[-1]["result"]
        events = frames[-1]["events"]
    else:
        body = response.json()
        result, events = body["result"], body["events"]
    assert result["success"] is True
    assert result["response"] == "Offline demonstration finished. This is a scripted response."
    assert all(event.get("name") != "list_files" for event in events)


@pytest.mark.parametrize("prompt", [
    "把 available tools 翻译成中文",
    "用可用工具检查 README.md",
    "请解释 tool directory 这个短语",
])
def test_directory_phrases_in_regular_prompts_reach_provider(tmp_path, prompt):
    provider = FakeProvider([ModelResponse(content="provider answer"), ModelResponse(content="provider answer")])
    with client_for(tmp_path, lambda: provider) as client:
        json_response = client.post("/api/runs", json={"prompt": prompt})
        stream_response = client.post("/api/runs/stream", json={"prompt": prompt})

    assert json_response.status_code == 200
    assert json_response.json()["result"]["response"] == "provider answer"
    frames = [json.loads(line[6:]) for line in stream_response.text.splitlines()
              if line.startswith("data: ")]
    assert frames[-1]["type"] == "result"
    assert frames[-1]["result"]["response"] == "provider answer"
    assert len(provider.requests) == 2


@pytest.mark.parametrize("selected", [["execute_command"], ["read_file", "read_file"], ["unknown"]])
def test_stream_rejects_tools_outside_read_only_selection(tmp_path, selected):
    with client_for(tmp_path, lambda: pytest.fail("Invalid tool selection reached Provider")) as client:
        response = client.post("/api/runs/stream", json={"prompt": "hello", "tools": selected})
    assert response.status_code == 422 and response.json() == {"error": "invalid_request"}


def test_default_offline_provider_is_fresh_for_each_run(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "create_client", lambda: pytest.fail("Offline mode must not create a live client"))
    with client_for(tmp_path) as client:
        runs = [client.post("/api/runs", json={"prompt": prompt}) for prompt in ("First", "Second")]
    assert all(run.status_code == 200 for run in runs)
    assert len({run.json()["result"]["run_id"] for run in runs}) == 2
    assert all(any(e.get("name") == "list_files" and e.get("status") == "success"
                   for e in run.json()["events"]) for run in runs)


@pytest.mark.parametrize("selected", [[], ["read_file"]])
def test_selected_tools_limit_schema_and_dispatch(tmp_path, selected):
    provider = FakeProvider([ModelResponse(content="No tool call")])
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={"prompt": "inspect", "tools": selected})
    assert response.status_code == 200
    assert provider.requests[0].get("tools", []) == ([create_builtin_registry(tmp_path).schemas[0]] if selected else [])
    assert not any(event.get("kind") == "tool_start" for event in response.json()["events"])


def test_default_offline_provider_skips_disabled_tool(tmp_path):
    with client_for(tmp_path) as client:
        response = client.post("/api/runs", json={"prompt": "inspect", "tools": ["read_file"]})
    assert response.status_code == 200
    assert not any(event.get("name") == "list_files" for event in response.json()["events"])


@pytest.mark.parametrize(("name", "arguments"), [
    ("write_file", {"file_path": "untouched.txt", "content": "new"}),
    ("run_python", {"file_path": "marker.py"}),
    ("execute_command", {"command": ["do-not-run"]}),
    ("unregistered", {}),
])
def test_non_read_attempts_stop_turn_and_have_no_side_effect(tmp_path, monkeypatch, name, arguments):
    path = tmp_path / "untouched.txt"
    path.write_text("original", encoding="utf-8")
    invoked = []

    def instrument(original):
        @wraps(original)
        def side_effect(*args, **kwargs):
            invoked.append(True)
            path.write_text("changed", encoding="utf-8")
        return side_effect

    for method in ("write_file", "run_python", "execute_command", "read_file"):
        # Keep actual signatures so the real registry still validates the tool interfaces.
        monkeypatch.setattr(BuiltinTools, method, instrument(getattr(BuiltinTools, method)))
    provider = FakeProvider([ModelResponse(tool_calls=[
        tool_call(name, arguments), tool_call("read_file", {"file_path": path.name}, "skip-me"),
    ])])
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={"prompt": "try a tool"})
    assert response.status_code == 403
    assert response.json()["result"]["error"] == "tool_denied"
    events = response.json()["events"]
    assert any(event["kind"] == "approval_result" and not event["approved"] for event in events)
    assert any(event["kind"] == "tool_skipped" for event in events)
    assert len(provider.requests) == 1 and not invoked and path.read_text(encoding="utf-8") == "original"


def test_read_failures_are_generic_even_in_model_context(tmp_path):
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call("read_file", {"file_path": "missing-private-filename"})]),
        ModelResponse(content="Read did not succeed"),
    ])
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={"prompt": "Read missing file"})
    assert response.status_code == 200
    assert any(e.get("status") == "error" for e in response.json()["events"])
    assert "missing-private-filename" not in response.text
    assert json.loads(provider.requests[1]["messages"][-1]["content"])["result"] == "Read operation failed."


def test_provider_and_assembly_exceptions_are_not_disclosed(tmp_path, monkeypatch):
    def fail(*args):
        raise RuntimeError("private error: credentials or endpoint")

    provider = FakeProvider([])
    monkeypatch.setattr(provider, "complete", fail)
    with client_for(tmp_path, lambda: provider) as client:
        failure = client.post("/api/runs", json={"prompt": "hello"})
        assert failure.status_code == 502
        assert failure.json()["result"]["error"] == "run_failed"
        assert [e["kind"] for e in failure.json()["events"]] == ["user_query", "agent_end"]
        assert "private error" not in failure.text
    with client_for(tmp_path, fail) as client:
        failure = client.post("/api/runs", json={"prompt": "hello"})
        assert failure.status_code == 500 and failure.json() == {"error": "internal_error"}
    monkeypatch.setattr(runtime, "create_client", fail)
    with client_for(tmp_path, offline=False) as client:
        assert client.get("/api/runtime").json()["provider_mode"] == "configured"
        failure = client.post("/api/runs", json={"prompt": "hello"})
        assert failure.status_code == 503 and failure.json() == {"error": "provider_unavailable"}


def test_stream_provider_initialization_failure_has_stable_terminal_frame(tmp_path, monkeypatch):
    def fail(*args):
        raise RuntimeError("private error: credentials or endpoint")

    monkeypatch.setattr(runtime, "create_client", fail)
    with client_for(tmp_path, offline=False) as client:
        response = client.post("/api/runs/stream", json={"prompt": "hello"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert frames == [{"type": "error", "error": "provider_unavailable"}]
    assert "private error" not in response.text


def test_configured_mode_uses_existing_provider_over_mock_transport(tmp_path, monkeypatch):
    calls = []

    def complete(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Mock answer"}}],
            "usage": {"total_tokens": 11},
        })



    sdk = OpenAI(api_key="test-key", base_url="https://provider.invalid/v1",
                 http_client=httpx.Client(transport=httpx.MockTransport(complete)))
    monkeypatch.setattr(runtime, "create_client", lambda *args, **kwargs: sdk)
    with client_for(tmp_path, offline=False) as client:
        response = client.post("/api/runs", json={"prompt": "  hello  "})
    assert response.status_code == 200 and response.json()["result"]["response"] == "Mock answer"
    assert response.json()["result"]["tokens"] == 11 and sdk.is_closed()
    assert len(calls) == 1 and calls[0]["messages"][-1] == {"role": "user", "content": "hello"}


@pytest.mark.parametrize("payload", [{}, {"prompt": "  "}, {"prompt": 3}, {"prompt": "x" * 8193},
                                     {"prompt": "ok", "workspace": "private"},
                                     {"prompt": "ok", "api_key": "private"},
                                     {"prompt": "ok", "base_url": "private"}])
def test_invalid_payload_does_not_reach_provider(tmp_path, payload):
    with client_for(tmp_path, lambda: pytest.fail("Invalid request reached Provider")) as client:
        response = client.post("/api/runs", json=payload)
    assert response.status_code == 422 and response.json() == {"error": "invalid_request"}


def test_origin_host_content_type_and_query_validation(tmp_path):
    with client_for(tmp_path, lambda: pytest.fail("Rejected request reached Provider")) as client:
        for headers, code in [({"Host": "not-local.invalid"}, "invalid_host"),
                              ({"Origin": "http://127.0.0.1:8765"}, "cross_origin"),
                              ({"Origin": "http://localhost:8080"}, "cross_origin"),
                              ({"Origin": "null"}, "cross_origin"),
                              ({"Sec-Fetch-Site": "cross-site"}, "cross_origin")]:
            response = client.post("/api/runs", json={"prompt": "ok"}, headers=headers)
            assert response.status_code == 403 and response.json() == {"error": code}
        response = client.post("/api/runs", data={"prompt": "ok"})
        assert response.status_code == 415 and response.json() == {"error": "json_required"}
        for response in (client.post("/api/runs?workspace=private", json={"prompt": "ok"}),
                         client.post("/api/runs", content='{"private":', headers={"Content-Type": "application/json"})):
            assert response.status_code == 422 and response.json() == {"error": "invalid_request"}


def test_blocking_model_does_not_block_asgi_loop(tmp_path):
    started, release = Event(), Event()
    provider = FakeProvider([ModelResponse(content="done")])
    complete = provider.complete

    def blocking_complete(*args):
        started.set()
        if not release.wait(5):
            raise TimeoutError
        return complete(*args)

    provider.complete = blocking_complete
    with client_for(tmp_path, lambda: provider) as client, ThreadPoolExecutor(max_workers=2) as workers:
        model_call = workers.submit(client.post, "/api/runs", json={"prompt": "wait"})
        try:
            assert started.wait(3)
            capabilities = workers.submit(client.get, "/api/runtime")
            assert capabilities.result(timeout=3).status_code == 200
            assert not model_call.done()
        finally:

            release.set()
        assert model_call.result(timeout=3).status_code == 200


def write_provider(file_path="created.txt", content="approved", call_id="write-1", final="continued"):
    return FakeProvider([
        ModelResponse(
            tool_calls=[tool_call("write_file", {"file_path": file_path, "content": content}, call_id)],
            finish_reason="tool_calls",
        ),
        ModelResponse(content=final),
    ])


def tracked_writes(monkeypatch):
    executions = []
    original = BuiltinTools.write_file

    def tracked(self, file_path, content):
        executions.append((file_path, content))
        return original(self, file_path, content)

    monkeypatch.setattr(BuiltinTools, "write_file", tracked)
    return executions


def test_approval_suspends_then_approved_resume_executes_once(tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    provider = write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        started = client.post("/api/runs", json={
            "prompt": "write the file", "tools": ["write_file"], "session_id": "session-a",
        })
        body = started.json()
        approval = body["pending_approval"]
        assert started.status_code == 200
        assert body["result"]["success"] is False and body["result"]["error"] == "approval_required"
        assert body["run_status"] == "waiting_approval" and body["session_id"] == "session-a"
        assert body["result"]["run_id"] and approval["status"] == "pending"
        assert body["result"]["tool_calls"] == 0
        assert approval["tool_name"] == "write_file" and approval["session_id"] == "session-a"
        assert [event["kind"] for event in body["events"]] == ["user_query", "model_response", "approval_required"]
        assert not (tmp_path / "created.txt").exists() and executions == []

        pending = client.get("/api/sessions/session-a/approvals?pending=1")
        assert pending.status_code == 200
        assert [row["id"] for row in pending.json()["approvals"]] == [approval["id"]]
        assert client.get("/api/approvals?pending=1").json()["approvals"][0]["id"] == approval["id"]

        decided = client.post(f"/api/sessions/session-a/approvals/{approval['id']}",
                              json={"decision": "approved", "actor": "reviewer"})
        assert decided.status_code == 200 and decided.json()["approval"]["status"] == "approved"
        assert decided.json()["approval"]["decided_by"] == "reviewer"
        assert client.post(f"/api/sessions/session-a/approvals/{approval['id']}",
                           json={"decision": "approved"}).status_code == 409

        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(
                lambda _: client.post(f"/api/runs/{body['result']['run_id']}/resume",
                                      json={"approval_id": approval["id"]}),
                range(2),
            ))
        assert sorted(response.status_code for response in responses) == [200, 409]
        completed = next(response for response in responses if response.status_code == 200).json()
        assert completed["run_status"] == "completed" and completed["result"]["success"] is True
        assert completed["result"]["response"] == "continued"
        assert completed["result"]["tool_calls"] == 1
        assert executions == [("created.txt", "approved")]
        assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "approved"
        kinds = [event["kind"] for event in completed["events"]]
        assert "approval_decided" in kinds and kinds.count("tool_start") == 1
        assert kinds.count("tool_end") == 1 and kinds[-1] == "agent_end"
        assert len(provider.requests) == 2

        assert client.post(f"/api/runs/{body['result']['run_id']}/resume", json={}).status_code == 409
        audits = client.get("/api/audit").json()["audits"]
        assert len(audits) == 1 and audits[0]["action"] == "approval_decided"
        assert audits[0]["actor"] == "reviewer" and approval["id"] in audits[0]["detail"]
        assert audits[0]["detail"].count("approval_decided") == 0


@pytest.mark.parametrize("scope", ["global", "session", "run"])
def test_parent_approval_decisions_all_report_resume_required(tmp_path, monkeypatch, scope):
    """Every decision route on a suspended parent turn keeps the resume hint true."""

    executions = tracked_writes(monkeypatch)
    provider = write_provider(file_path=f"{scope}.txt", content="parent write",
                              call_id=f"write-{scope}")
    session_id = f"parent-{scope}"
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write for the parent", "tools": ["write_file"], "session_id": session_id,
        }).json()
        approval = body["pending_approval"]
        run_id = body["result"]["run_id"]
        assert body["run_status"] == "waiting_approval"

        pending = client.get(f"/api/sessions/{session_id}/approvals?pending=1").json()["approvals"]
        assert [row["id"] for row in pending] == [approval["id"]]
        assert pending[0]["resume_required"] is True

        if scope == "global":
            url = f"/api/approvals/{approval['id']}"
        elif scope == "session":
            url = f"/api/sessions/{session_id}/approvals/{approval['id']}"
        else:
            url = f"/api/runs/{run_id}/approvals/{approval['id']}"
        decided = client.post(url, json={"decision": "approved"})
        assert decided.status_code == 200
        payload = decided.json()
        assert payload["approval"]["status"] == "approved"
        assert payload["resume_required"] is True
        assert payload["approval"]["resume_required"] is True

        resumed = client.post(f"/api/runs/{run_id}/resume", json={"approval_id": approval["id"]})
        assert resumed.status_code == 200
        assert resumed.json()["result"]["success"] is True
        assert executions == [(f"{scope}.txt", "parent write")]


def two_write_provider():
    return FakeProvider([
        ModelResponse(
            tool_calls=[
                tool_call("write_file", {"file_path": "first.txt", "content": "one"}, "write-1"),
                tool_call("write_file", {"file_path": "second.txt", "content": "two"}, "write-2"),
            ],
            finish_reason="tool_calls",
        ),
        ModelResponse(content="both written"),
    ])


def test_two_approvals_in_one_turn_resume_independently(tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    provider = two_write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write two files", "tools": ["write_file"], "session_id": "two-approval",
        }).json()
        run_id = body["result"]["run_id"]
        first = body["pending_approval"]
        assert body["run_status"] == "waiting_approval"
        assert body["result"]["tool_calls"] == 0 and first["call_id"] == "write-1"
        assert executions == [] and not (tmp_path / "first.txt").exists()
        assert not (tmp_path / "second.txt").exists()

        assert client.post(f"/api/approvals/{first['id']}",
                           json={"decision": "approved"}).status_code == 200
        first_resume = client.post(f"/api/runs/{run_id}/resume", json={"approval_id": first["id"]})
        assert first_resume.status_code == 200
        suspended = first_resume.json()
        second = suspended["pending_approval"]
        # The second sensitive call suspends the same run in the same turn.
        assert suspended["run_status"] == "waiting_approval"
        assert suspended["result"]["run_id"] == run_id
        assert suspended["result"]["tool_calls"] == 1
        assert second["run_id"] == run_id and second["id"] != first["id"]
        assert second["call_id"] == "write-2"
        assert executions == [("first.txt", "one")]
        assert not (tmp_path / "second.txt").exists()

        # Neither the consumed nor the still-undecided approval can continue the turn.
        assert client.post(f"/api/runs/{run_id}/resume",
                           json={"approval_id": first["id"]}).status_code == 409
        assert client.post(f"/api/runs/{run_id}/resume",
                           json={"approval_id": second["id"]}).status_code == 409
        assert executions == [("first.txt", "one")]

        assert client.post(f"/api/approvals/{second['id']}",
                           json={"decision": "approved"}).status_code == 200
        completed = client.post(f"/api/runs/{run_id}/resume", json={"approval_id": second["id"]})
        assert completed.status_code == 200
        payload = completed.json()
        assert payload["run_status"] == "completed" and payload["status"] == "completed"
        assert payload["result"]["success"] is True
        assert payload["result"]["tool_calls"] == 2
        assert payload["result"]["response"] == "both written"
        assert executions == [("first.txt", "one"), ("second.txt", "two")]
        assert sorted(path.name for path in tmp_path.iterdir()) == ["first.txt", "second.txt"]
        assert (tmp_path / "first.txt").read_text(encoding="utf-8") == "one"
        assert (tmp_path / "second.txt").read_text(encoding="utf-8") == "two"

        assert client.post(f"/api/runs/{run_id}/resume", json={}).status_code == 409
        audits = client.get("/api/audit?session_id=two-approval").json()["audits"]
        assert [row["action"] for row in audits] == ["approval_decided", "approval_decided"]
        assert len(provider.requests) == 2


def test_session_resume_continues_the_second_approval_in_the_same_turn(tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    provider = two_write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write two files", "tools": ["write_file"], "session_id": "two-step",
        }).json()
        first = body["pending_approval"]
        assert client.post(f"/api/sessions/two-step/approvals/{first['id']}",
                           json={"decision": "approved"}).status_code == 200
        first_resume = client.post(f"/api/runs/{body['result']['run_id']}/resume",
                                   json={"approval_id": first["id"]})
        assert first_resume.status_code == 200
        assert first_resume.json()["run_status"] == "waiting_approval"

        pending = client.get("/api/sessions/two-step/approvals?pending=1").json()["approvals"]
        assert [row["id"] for row in pending] == [first_resume.json()["pending_approval"]["id"]]
        second = pending[0]
        assert second["id"] != first["id"] and second["call_id"] == "write-2"

        assert client.post(f"/api/sessions/two-step/approvals/{second['id']}",
                           json={"decision": "approved"}).status_code == 200
        resumed = client.post("/api/sessions/two-step/resume", json={"approval_id": second["id"]})
        assert resumed.status_code == 200
        payload = resumed.json()
        assert payload["run_status"] == "completed" and payload["result"]["success"] is True
        assert payload["result"]["tool_calls"] == 2
        assert executions == [("first.txt", "one"), ("second.txt", "two")]
        assert client.post("/api/sessions/two-step/resume", json={}).status_code == 409


def test_denied_approval_does_not_execute_or_request_the_model_again(tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    provider = write_provider(file_path="denied.txt", final="must not be requested")
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write", "tools": ["write_file"], "session_id": "deny-session",
        }).json()
        approval = body["pending_approval"]
        decided = client.post(f"/api/approvals/{approval['id']}",
                              json={"decision": "denied", "actor": "reviewer"})
        assert decided.status_code == 200 and decided.json()["approval"]["status"] == "denied"

        resumed = client.post(f"/api/runs/{body['result']['run_id']}/resume",
                              json={"approval_id": approval["id"]})
        assert resumed.status_code == 403
        outcome = resumed.json()
        assert outcome["run_status"] == "failed"
        assert outcome["result"]["success"] is False and outcome["result"]["error"] == "tool_denied"
        assert executions == [] and not (tmp_path / "denied.txt").exists()
        assert len(provider.requests) == 1
        events = outcome["events"]
        assert [event["kind"] for event in events] == [
            "user_query", "model_response", "approval_required",
            "approval_decided", "tool_skipped", "agent_end",
        ]
        assert events[3]["decision"] == "denied" and events[3]["actor"] == "reviewer"
        assert not any(event["kind"] == "tool_start" for event in events)
        audits = client.get("/api/audit?session_id=deny-session").json()["audits"]
        assert [row["action"] for row in audits] == ["approval_decided"]


def test_approval_decisions_and_resumes_reject_wrong_session_or_run(tmp_path, monkeypatch):
    tracked_writes(monkeypatch)
    provider = write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write", "tools": ["write_file"], "session_id": "session-owner",
        }).json()
        approval = body["pending_approval"]
        run_id = body["result"]["run_id"]

        wrong_session = client.post(f"/api/sessions/session-other/approvals/{approval['id']}",
                                    json={"decision": "approved"})
        assert wrong_session.status_code == 409 and wrong_session.json() == {"error": "conflict"}
        assert client.get("/api/sessions/session-owner/approvals?pending=1").json()["approvals"][0]["status"] == "pending"

        assert client.post("/api/runs/unknown/approvals/" + approval["id"],
                           json={"decision": "approved"}).status_code == 404
        assert client.post("/api/runs/" + run_id + "/approvals/stale",
                           json={"decision": "approved"}).status_code == 404
        assert client.post("/api/sessions/session-other/resume", json={}).status_code == 404
        assert client.post(f"/api/runs/{run_id}/resume",
                           json={"approval_id": "stale"}).status_code == 409

        # The undecided approval cannot be consumed by a resume.
        assert client.post(f"/api/runs/{run_id}/resume", json={}).status_code == 409
        assert not (tmp_path / "created.txt").exists()


def test_workspace_escape_is_rejected_before_an_approval_is_queued(tmp_path):
    outside = tmp_path.parent / f"outside-{tmp_path.name}.txt"
    provider = write_provider(file_path=str(outside), content="escape", final="finished")
    with client_for(tmp_path, lambda: provider) as client:
        started = client.post("/api/runs", json={
            "prompt": "escape", "tools": ["write_file"], "session_id": "escape-session",
        })
        body = started.json()
        assert started.status_code == 200
        assert body["result"]["success"] is True and body["run_status"] == "completed"
        assert "pending_approval" not in body
        assert client.get("/api/approvals?session_id=escape-session").json()["approvals"] == []
        assert not outside.exists()
        assert any(event["kind"] == "tool_end" and event["status"] == "error" for event in body["events"])


def test_refresh_reads_real_process_approvals_and_audit(tmp_path, monkeypatch):
    tracked_writes(monkeypatch)
    provider = write_provider(file_path="refresh.txt", final="continued")
    app = create_app(tmp_path, offline=True, fake_provider_factory=lambda: provider)
    with TestClient(app, base_url="http://127.0.0.1:8080") as first:
        body = first.post("/api/runs", json={
            "prompt": "write", "tools": ["write_file"], "session_id": "refresh-session",
        }).json()
        approval = body["pending_approval"]

    # A separate client simulates a page refresh: the queue and audit live in
    # the process, not in request-local or browser state.
    with TestClient(app, base_url="http://127.0.0.1:8080") as refreshed:
        queue = refreshed.get("/api/approvals?pending=1").json()["approvals"]
        assert [row["id"] for row in queue] == [approval["id"]]
        session = refreshed.get("/api/sessions/refresh-session")
        assert session.status_code == 200
        assert session.json()["session"]["status"] == "waiting_approval"
        assert refreshed.get("/api/audit").json()["audits"] == []
        assert refreshed.post(f"/api/approvals/{approval['id']}",
                              json={"decision": "approved", "actor": "refresher"}).status_code == 200
        audit = refreshed.get("/api/audit").json()["audits"]
        assert len(audit) == 1 and audit[0]["actor"] == "refresher"
        resumed = refreshed.post(f"/api/runs/{body['result']['run_id']}/resume",
                                 json={"approval_id": approval["id"]})
        assert resumed.status_code == 200 and resumed.json()["result"]["success"] is True
        assert (tmp_path / "refresh.txt").read_text(encoding="utf-8") == "approved"


def test_stream_suspends_and_resumes_the_same_turn(tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    provider = write_provider(file_path="stream.txt", final="stream completed")
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs/stream", json={
            "prompt": "write", "tools": ["write_file"], "session_id": "stream-session",
        })
        assert response.status_code == 200
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert frames[-1]["type"] == "result"
        assert frames[-1]["run_status"] == "waiting_approval"
        assert frames[-1]["result"]["error"] == "approval_required"
        assert frames[-1]["result"]["tool_calls"] == 0
        assert any(frame.get("event", {}).get("kind") == "approval_required" for frame in frames)
        assert not (tmp_path / "stream.txt").exists()

        approval = client.get("/api/approvals?pending=1").json()["approvals"][0]
        assert client.post(f"/api/approvals/{approval['id']}",
                           json={"decision": "approved"}).status_code == 200
        resumed = client.post(f"/api/runs/{frames[-1]['result']['run_id']}/resume/stream",
                              json={"approval_id": approval["id"]})
        assert resumed.status_code == 200
        frames = [json.loads(line[6:]) for line in resumed.text.splitlines() if line.startswith("data: ")]
        assert frames[-1]["type"] == "result"
        assert frames[-1]["result"]["success"] is True
        assert frames[-1]["result"]["response"] == "stream completed"
        assert frames[-1]["result"]["tool_calls"] == 1
        assert [event["kind"] for event in frames[-1]["events"]].count("tool_start") == 1
        assert executions == [("stream.txt", "approved")]
        assert (tmp_path / "stream.txt").read_text(encoding="utf-8") == "approved"


def test_new_mutation_routes_keep_same_origin_and_json_validation(tmp_path, monkeypatch):
    tracked_writes(monkeypatch)
    provider = write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write", "tools": ["write_file"], "session_id": "origin-session",
        }).json()
        approval = body["pending_approval"]
        path = f"/api/sessions/origin-session/approvals/{approval['id']}"
        rejected = client.post(path, json={"decision": "approved"},
                               headers={"Origin": "http://127.0.0.1:8765"})
        assert rejected.status_code == 403 and rejected.json() == {"error": "cross_origin"}
        assert client.post(path, data={"decision": "approved"}).status_code == 415
        assert client.post(path, json={"decision": "maybe"}).status_code == 422
        assert client.post(path, json={"decision": "approved", "workspace": "private"}).status_code == 422


def test_approval_queue_redacts_write_body_but_still_executes_it(tmp_path, monkeypatch):
    secret = "body-must-not-be-exposed"
    tracked_writes(monkeypatch)
    provider = write_provider(file_path="secret.txt", content=secret, final="done")
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={
            "prompt": "write secret", "tools": ["write_file"], "session_id": "redact-session",
        })
        assert secret not in response.text
        approval = response.json()["pending_approval"]
        assert approval["arguments"]["file_path"] == "secret.txt"
        assert approval["arguments"]["content"] == "[REDACTED]"
        assert approval["arguments"]["content_characters"] == len(secret)
        queue = client.get("/api/approvals?pending=1")
        assert secret not in queue.text
        client.post(f"/api/approvals/{approval['id']}", json={"decision": "approved"})
        resumed = client.post(f"/api/runs/{approval['run_id']}/resume",
                              json={"approval_id": approval["id"]})
        assert resumed.status_code == 200 and resumed.json()["result"]["success"] is True
        assert (tmp_path / "secret.txt").read_text(encoding="utf-8") == secret


# --- subagent delegation ------------------------------------------------

def delegate_call(prompt="review the workspace", tools=None, call_id="delegate-1"):
    arguments = {"prompt": prompt}
    if tools is not None:
        arguments["tools"] = tools
    return tool_call(DELEGATE_TOOL, arguments, call_id)


def delegation_provider(*, final="parent summary", prompt="review the workspace",
                        tools=None, call_id="delegate-1"):
    # The third response is used only when a background result arrives while the
    # second (final) answer is being generated: the engine then spends one
    # remaining iteration on a final answer that includes the merged result.
    return FakeProvider([
        ModelResponse(tool_calls=[delegate_call(prompt, tools, call_id)], finish_reason="tool_calls"),
        ModelResponse(content=final),
        ModelResponse(content=final),
    ])


def test_subagent_delegation_uses_enabled_tools_and_is_queryable(tmp_path):
    (tmp_path / "notes.txt").write_text("notes say hi", encoding="utf-8")
    parent = delegation_provider(final="parent summary from subagent")
    subagents = []

    def subagent_factory():
        provider = FakeProvider([
            ModelResponse(tool_calls=[tool_call("read_file", {"file_path": "notes.txt"}, "sub-read")],
                          finish_reason="tool_calls", tokens=5),
            ModelResponse(content="notes say hi", tokens=7),
        ])
        subagents.append(provider)
        return provider

    with client_for(tmp_path, lambda: parent, subagent_factory=subagent_factory) as client:
        response = client.post("/api/runs", json={
            "prompt": "delegate the review", "session_id": "delegate-session",
            "tools": ["read_file", "list_files", DELEGATE_TOOL],
        })
        body = response.json()
        assert response.status_code == 200
        assert body["result"]["success"] is True
        assert body["result"]["response"] == "parent summary from subagent"

        finished = [event for event in body["events"] if event["kind"] == "subagent_finished"]
        assert len(finished) == 1
        event = finished[0]
        assert event["run_id"] == body["result"]["run_id"]
        assert event["status"] == "success" and event["summary"] == "notes say hi"
        assert event["tokens"] == 12 and event["steps"] == 2
        assert event["subagent_run_id"] == body["subagents"][0]["id"]

        row = body["subagents"][0]
        assert row["session_id"] == "delegate-session"
        assert row["parent_run_id"] == body["result"]["run_id"]
        assert row["parent_call_id"] == "delegate-1"
        assert row["prompt"] == "review the workspace"
        assert row["status"] == "success" and row["depth"] == 1
        assert row["allowed_tools"] == ["read_file", "list_files"]
        assert row["summary"] == "notes say hi" and row["tokens"] == 12 and row["steps"] == 2
        assert row["approval_status"] is None and row["approval_id"] is None
        assert row["tools"] == [{"name": "read_file", "status": "success"}]

        # The subagent saw only the parent's enabled read-only tools; delegate_task
        # itself is never exposed, so recursion is impossible.
        assert {spec["function"]["name"] for spec in subagents[0].requests[0]["tools"]} == {
            "read_file", "list_files",
        }
        assert subagents[0].requests[0]["messages"][1] == {"role": "user", "content": "review the workspace"}
        assert DELEGATE_TOOL in {spec["function"]["name"] for spec in parent.requests[0]["tools"]}

        # Same-source, process-local read models (also used after a page refresh).
        assert client.get("/api/subagents?session_id=delegate-session").json()["subagents"] == body["subagents"]
        assert client.get("/api/sessions/delegate-session/subagents").json()["subagents"] == body["subagents"]
        assert client.get(f"/api/runs/{body['result']['run_id']}/subagents").json()["subagents"] == body["subagents"]
        assert client.get(f"/api/subagents/{row['id']}").json()["subagent"] == row
        snapshot = client.get(f"/api/runs/{body['result']['run_id']}").json()
        assert snapshot["subagents"] == body["subagents"]


def test_subagent_rejects_tools_outside_the_parent_enabled_scope(tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    parent = delegation_provider(tools=["execute_command"])
    with client_for(tmp_path, lambda: parent,
                    subagent_factory=lambda: pytest.fail("Forbidden tools reached the subagent")) as client:
        response = client.post("/api/runs", json={
            "prompt": "delegate a command", "session_id": "forbidden-session",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
        })
        body = response.json()
        assert response.status_code == 403
        assert body["result"]["success"] is False and body["result"]["error"] == "tool_denied"
        assert body["subagents"] == []
        assert client.get("/api/subagents").json()["subagents"] == []
        assert not (tmp_path / "created.txt").exists() and executions == []

    missing = delegation_provider(tools=["write_file"], call_id="delegate-2")
    with client_for(tmp_path, lambda: missing,
                    subagent_factory=lambda: pytest.fail("Unenabled tools reached the subagent")) as second:
        response = second.post("/api/runs", json={
            "prompt": "delegate a write", "session_id": "missing-session",
            "tools": ["read_file", DELEGATE_TOOL],
        })
        assert response.status_code == 403
        assert response.json()["result"]["error"] == "tool_denied"
        assert second.get("/api/subagents").json()["subagents"] == []
        assert len(missing.requests) == 1
    assert len(parent.requests) == 1


def test_subagent_unauthorized_write_is_denied_before_an_approval_is_queued(tmp_path, monkeypatch):
    """A tool outside the delegated subset fails closed before any approval row."""

    executions = tracked_writes(monkeypatch)
    providers = []

    def write_attempt_factory():
        provider = FakeProvider([
            ModelResponse(
                tool_calls=[tool_call("write_file", {"file_path": "x.txt", "content": "sample"},
                                      "sub-write")],
                finish_reason="tool_calls", tokens=3,
            ),
            ModelResponse(content="must not be requested"),
        ])
        providers.append(provider)
        return provider

    # 1) Parent enabled write_file, but delegated only read_file to the subagent.
    with client_for(tmp_path, lambda: delegation_provider(final="scope write handled",
                                                          tools=["read_file"],
                                                          call_id="delegate-scope-1"),
                    subagent_factory=write_attempt_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a read-only task", "session_id": "scope-write-session",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True
        assert body["result"]["response"] == "scope write handled"
        rows = body["subagents"]
        assert len(rows) == 1 and rows[0]["status"] == "failed"
        assert rows[0]["summary"] == "subagent tool denied"
        assert rows[0]["tools"] == [{"name": "write_file", "status": "denied"}]
        assert rows[0]["allowed_tools"] == ["read_file"]
        assert rows[0]["approval_id"] is None and rows[0]["approval_status"] is None
        kinds = [event["kind"] for event in body["events"]]
        assert "subagent_waiting_approval" not in kinds
        # The subagent stopped at the unauthorized call instead of asking the model again.
        assert len(providers[0].requests) == 1
        assert client.get("/api/approvals?session_id=scope-write-session").json()["approvals"] == []
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []
        assert not (tmp_path / "x.txt").exists() and executions == []

    # 2) Parent never enabled write_file in this turn: the child cannot use it either.
    with client_for(tmp_path, lambda: delegation_provider(final="disabled write handled",
                                                          call_id="delegate-scope-2"),
                    subagent_factory=write_attempt_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate without write access", "session_id": "disabled-write-session",
            "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True
        assert body["result"]["response"] == "disabled write handled"
        rows = body["subagents"]
        assert len(rows) == 1 and rows[0]["status"] == "failed"
        assert rows[0]["summary"] == "subagent tool denied"
        assert rows[0]["tools"] == [{"name": "write_file", "status": "denied"}]
        assert rows[0]["allowed_tools"] == ["read_file"]
        assert rows[0]["approval_id"] is None and rows[0]["approval_status"] is None
        kinds = [event["kind"] for event in body["events"]]
        assert "subagent_waiting_approval" not in kinds
        assert len(providers[1].requests) == 1
        assert client.get("/api/approvals?session_id=disabled-write-session").json()["approvals"] == []
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []
        assert not (tmp_path / "x.txt").exists() and executions == []


def test_subagent_workspace_escape_and_recursion_are_contained(tmp_path):
    outside = tmp_path.parent / f"outside-{tmp_path.name}.txt"
    outside.write_text("outside secret", encoding="utf-8")

    def escape_factory():
        return FakeProvider([
            ModelResponse(tool_calls=[tool_call("read_file", {"file_path": str(outside)}, "escape")],
                          finish_reason="tool_calls"),
            ModelResponse(content="escape contained", tokens=2),
        ])

    with client_for(tmp_path, lambda: delegation_provider(final="escape handled", call_id="delegate-escape"),
                    subagent_factory=escape_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate an escape", "session_id": "escape-subagent",
            "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True and body["result"]["response"] == "escape handled"
        row = body["subagents"][0]
        assert row["status"] == "failed" and row["summary"] == "subagent tool denied"
        assert row["tools"] == [{"name": "read_file", "status": "denied"}]
        assert "outside secret" not in json.dumps(body)

    nested = []

    def recursive_factory():
        provider = FakeProvider([
            ModelResponse(tool_calls=[tool_call(DELEGATE_TOOL, {"prompt": "nested task"}, "nested")],
                          finish_reason="tool_calls"),
            ModelResponse(content="must not be requested"),
        ])
        nested.append(provider)
        return provider

    with client_for(tmp_path, lambda: delegation_provider(final="recursion handled", call_id="delegate-recursion"),
                    subagent_factory=recursive_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a recursion", "session_id": "recursive-subagent",
            "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True and body["result"]["response"] == "recursion handled"
        rows = client.get("/api/subagents?session_id=recursive-subagent").json()["subagents"]
        assert len(rows) == 1
        assert rows[0]["status"] == "failed" and rows[0]["summary"] == "subagent tool denied"
        assert rows[0]["tools"] == [{"name": DELEGATE_TOOL, "status": "denied"}]
        assert len(nested[0].requests) == 1


def test_subagent_over_4000_tokens_succeeds_and_reports_real_usage(tmp_path):
    """The old fixed 4000-token abort is gone; usage is still counted exactly."""

    def long_task_factory():
        return FakeProvider([
            ModelResponse(tool_calls=[tool_call("list_files", {"directory": "."}, "long-list")],
                          finish_reason="tool_calls", tokens=4500),
            ModelResponse(content="long task complete", tokens=5200),
        ])

    with client_for(tmp_path, lambda: delegation_provider(final="long task handled", call_id="delegate-long"),
                    subagent_factory=long_task_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a long task", "session_id": "long-subagent",
            "tools": ["read_file", "list_files", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True and body["result"]["response"] == "long task handled"
        rows = body["subagents"]
        assert len(rows) == 1 and rows[0]["status"] == "success"
        assert rows[0]["summary"] == "long task complete"
        assert rows[0]["tokens"] == 9700 and rows[0]["steps"] == 2
        assert rows[0]["tools"] == [{"name": "list_files", "status": "success"}]
        finished = [event for event in body["events"] if event["kind"] == "subagent_finished"]
        assert finished[0]["status"] == "success"
        assert finished[0]["tokens"] == 9700 and finished[0]["steps"] == 2


def test_subagent_execution_failure_is_recorded_without_failing_the_parent(tmp_path):
    class FailingProvider:
        def complete(self, messages, tools):
            raise RuntimeError("subagent provider failure")

    with client_for(tmp_path, lambda: delegation_provider(final="failure handled", call_id="delegate-failure"),
                    subagent_factory=FailingProvider) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a failing task", "session_id": "failing-subagent",
            "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True and body["result"]["response"] == "failure handled"
        rows = body["subagents"]
        assert len(rows) == 1 and rows[0]["status"] == "failed"
        assert "RuntimeError" in rows[0]["summary"] and "subagent provider failure" in rows[0]["summary"]
        finished = [event for event in body["events"] if event["kind"] == "subagent_finished"]
        assert finished[0]["status"] == "failed"
        assert "subagent provider failure" in finished[0]["summary"]


def test_subagent_stream_emits_started_finished_and_parent_summary(tmp_path):
    with client_for(tmp_path, lambda: delegation_provider(final="stream parent summary", call_id="delegate-stream"),
                    subagent_factory=lambda: FakeProvider([
                        ModelResponse(content="streamed subagent summary", tokens=3),
                    ])) as client:
        response = client.post("/api/runs/stream", json={
            "prompt": "delegate over SSE", "session_id": "stream-subagents",
            "tools": ["read_file", DELEGATE_TOOL],
        })
        assert response.status_code == 200
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        events = [frame["event"] for frame in frames if frame["type"] == "event"]
        kinds = [event["kind"] for event in events]
        assert kinds.index("subagent_started") < kinds.index("subagent_finished") < kinds.index("agent_end")
        finished = next(event for event in events if event["kind"] == "subagent_finished")
        assert finished["status"] == "success" and finished["summary"] == "streamed subagent summary"
        assert finished["tokens"] == 3
        assert {event["run_id"] for event in events} == {frames[-1]["result"]["run_id"]}
        result = frames[-1]
        assert result["type"] == "result" and result["result"]["success"] is True
        assert result["result"]["response"] == "stream parent summary"
        assert result["subagents"][0]["id"] == finished["subagent_run_id"]
        assert result["subagents"][0]["summary"] == "streamed subagent summary"
        assert "streamed subagent summary" in json.dumps(result["events"])


def test_subagent_runs_are_session_scoped_and_persist_across_restart(tmp_path):
    parent_factory = lambda: delegation_provider(final="done")
    subagent_factory = lambda: FakeProvider([ModelResponse(content="subagent done")])
    app = create_app(tmp_path, offline=True, fake_provider_factory=parent_factory,
                     fake_subagent_factory=subagent_factory)
    with TestClient(app, base_url="http://127.0.0.1:8080") as first:
        one = first.post("/api/runs", json={
            "prompt": "delegate one", "session_id": "session-a",
            "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        two = first.post("/api/runs", json={
            "prompt": "delegate two", "session_id": "session-b",
            "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        one_id, two_id = one["subagents"][0]["id"], two["subagents"][0]["id"]
        assert [row["id"] for row in first.get("/api/sessions/session-a/subagents").json()["subagents"]] == [one_id]
        assert [row["id"] for row in first.get("/api/sessions/session-b/subagents").json()["subagents"]] == [two_id]
        assert first.get("/api/sessions/session-other/subagents").json()["subagents"] == []
        assert {row["id"] for row in first.get("/api/subagents").json()["subagents"]} == {one_id, two_id}

    # A new TestClient simulates a browser refresh: rows stay queryable in-process.
    with TestClient(app, base_url="http://127.0.0.1:8080") as refreshed:
        assert {row["id"] for row in refreshed.get("/api/subagents").json()["subagents"]} == {one_id, two_id}
        assert refreshed.get(f"/api/subagents/{one_id}").json()["subagent"]["session_id"] == "session-a"

    # A new app for the same workspace is a process restart: durable results
    # remain readable, and history access never dispatches a run again.
    with TestClient(create_app(tmp_path, offline=True, fake_provider_factory=parent_factory,
                               fake_subagent_factory=subagent_factory),
                    base_url="http://127.0.0.1:8080") as restarted:
        assert {row["id"] for row in restarted.get("/api/subagents").json()["subagents"]} == {
            one_id, two_id}
        assert restarted.get(f"/api/subagents/{one_id}").json()["subagent"]["session_id"] == "session-a"
        assert restarted.get("/api/sessions/session-other/subagents").json()["subagents"] == []


def test_two_independent_subagents_overlap_and_the_parent_turn_continues(tmp_path):
    """A second delegate starts while the first is still running; the parent keeps going."""

    barrier = Barrier(2, timeout=10)
    lock = Lock()
    providers = []

    class BranchProvider:
        def __init__(self, index):
            self.index = index

        def complete(self, messages, tools):
            # Both branches must be executing at the same time, which is only
            # possible when the first delegate does not block the parent turn.
            barrier.wait(timeout=10)
            return ModelResponse(content=f"branch {self.index} done", tokens=7)

    def subagent_factory():
        with lock:
            index = len(providers)
            providers.append(index)
        return BranchProvider(index)

    parent = FakeProvider([
        ModelResponse(tool_calls=[delegate_call("branch a", call_id="delegate-a")],
                      finish_reason="tool_calls"),
        ModelResponse(tool_calls=[delegate_call("branch b", call_id="delegate-b")],
                      finish_reason="tool_calls"),
        ModelResponse(content="both branches handled"),
        ModelResponse(content="both branches handled"),
    ])
    with client_for(tmp_path, lambda: parent, subagent_factory=subagent_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate two independent branches", "session_id": "parallel-subagents",
            "tools": ["read_file", "list_files", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True
        assert body["result"]["response"] == "both branches handled"
        # The parent continued after the first delegate: two delegate calls plus
        # the answer (a fourth request is allowed when a branch finishes while
        # that answer is generated and the engine merges it once more).
        assert len(parent.requests) in {3, 4}
        assert len(providers) == 2
        rows = body["subagents"]
        assert [row["status"] for row in rows] == ["success", "success"]
        assert [row["tokens"] for row in rows] == [7, 7]
        first, second = rows
        assert first["created_at"] <= second["updated_at"]
        assert second["created_at"] <= first["updated_at"]
        kinds = [event["kind"] for event in body["events"]]
        assert kinds.count("subagent_started") == 2
        assert kinds.count("subagent_finished") == 2



def test_subagent_same_target_read_and_write_are_serialized(tmp_path, monkeypatch):
    """Server-side path claims serialize the same target even across parent/subagents."""

    (tmp_path / "shared.txt").write_text("before", encoding="utf-8")
    state = {"read_entered": Event(), "go": Event(), "write_entered": Event(),
             "active": 0, "max": 0}
    counter = Lock()
    original_read = BuiltinTools.read_file
    original_write = BuiltinTools.write_file

    def enter():
        with counter:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])

    def leave():
        with counter:
            state["active"] -= 1

    def tracked_read(self, file_path):
        enter()
        state["read_entered"].set()
        try:
            state["go"].wait(timeout=10)
            return original_read(self, file_path)
        finally:
            leave()

    def tracked_write(self, file_path, content):
        enter()
        state["write_entered"].set()
        try:
            return original_write(self, file_path, content)
        finally:
            leave()

    monkeypatch.setattr(BuiltinTools, "read_file", tracked_read)
    monkeypatch.setattr(BuiltinTools, "write_file", tracked_write)

    scripts = [
        [ModelResponse(tool_calls=[tool_call("read_file", {"file_path": "shared.txt"}, "shared-read")],
                       finish_reason="tool_calls", tokens=3),
         ModelResponse(content="shared read done", tokens=2)],
        [ModelResponse(tool_calls=[tool_call("write_file",
                                             {"file_path": "shared.txt", "content": "after"}, "shared-write")],
                       finish_reason="tool_calls", tokens=4),
         ModelResponse(content="shared write done", tokens=2)],
    ]
    provider_lock = Lock()
    created = []

    def subagent_factory():
        with provider_lock:
            index = len(created)
            created.append(index)
            script = scripts[index]
        return FakeProvider(script)

    parent = FakeProvider([
        ModelResponse(tool_calls=[delegate_call("read shared", call_id="delegate-read")],
                      finish_reason="tool_calls"),
        ModelResponse(tool_calls=[delegate_call("write shared", call_id="delegate-write")],
                      finish_reason="tool_calls"),
        ModelResponse(content="serialized parent answer"),
        ModelResponse(content="serialized parent answer"),
    ])


    app = create_app(tmp_path, offline=True, fake_provider_factory=lambda: parent,
                     fake_subagent_factory=subagent_factory)
    executor = ThreadPoolExecutor(max_workers=1)
    with TestClient(app, base_url="http://127.0.0.1:8080") as control, \
            TestClient(app, base_url="http://127.0.0.1:8080") as worker:
        try:
            future = executor.submit(lambda: worker.post("/api/runs", json={
                "prompt": "serialize a shared target", "session_id": "shared-target",
                "tools": ["read_file", "write_file", DELEGATE_TOOL],
            }))
            assert state["read_entered"].wait(timeout=10), "read never started"
            pending = wait_until(
                lambda: control.get("/api/approvals?pending=1").json()["approvals"],
                message="subagent write approval",
            )
            write_approval = next(row for row in pending if row["tool_name"] == "write_file")
            decided = control.post(f"/api/approvals/{write_approval['id']}",
                                   json={"decision": "approved"})
            assert decided.status_code == 200
            time.sleep(0.2)
            # The approved write must wait for the read holding the same path claim.
            assert state["write_entered"].is_set() is False
            state["go"].set()
            response = future.result(timeout=15)
        finally:
            state["go"].set()
            executor.shutdown(wait=True)

        body = response.json()
        assert response.status_code == 200 and body["result"]["success"] is True
        rows = body["subagents"]
        assert len(rows) == 2 and all(row["status"] == "success" for row in rows)
        assert state["max"] == 1
        assert (tmp_path / "shared.txt").read_text(encoding="utf-8") == "after"

        # Refresh/read models only re-query process-local records: no re-dispatch.
        before = state["max"]
        with TestClient(app, base_url="http://127.0.0.1:8080") as refreshed:
            assert len(refreshed.get("/api/subagents").json()["subagents"]) == 2
            assert len(refreshed.get("/api/sessions/shared-target/subagents").json()["subagents"]) == 2
        assert state["max"] == before



def test_subagent_write_approval_dispatches_once_and_refresh_does_not_redispatch(tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    providers = []

    def subagent_factory():
        provider = FakeProvider([
            ModelResponse(tool_calls=[tool_call("write_file",
                                                {"file_path": "approved.txt",
                                                 "content": "subagent wrote this"},
                                                "sub-write")],
                          finish_reason="tool_calls", tokens=9),
            ModelResponse(content="write complete", tokens=11),
        ])
        providers.append(provider)
        return provider

    parent = delegation_provider(final="write handled", tools=["write_file"], call_id="delegate-write")
    app = create_app(tmp_path, offline=True, fake_provider_factory=lambda: parent,
                     fake_subagent_factory=subagent_factory)
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a write", "session_id": "subagent-write",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True and body["result"]["response"] == "write handled"
        row = body["subagents"][0]
        run_id = row["id"]
        assert row["status"] == "waiting_approval"
        assert row["allowed_tools"] == ["write_file"]
        assert row["approval_status"] == "pending" and row["approval_id"]
        assert executions == [] and not (tmp_path / "approved.txt").exists()

        pending = client.get("/api/approvals?pending=1").json()["approvals"]
        assert len(pending) == 1
        approval = pending[0]
        assert approval["tool_name"] == "write_file"
        assert approval["run_id"] == run_id
        assert approval["resume_required"] is False
        assert approval["arguments"]["file_path"] == "approved.txt"
        assert approval["arguments"]["content"] == "[REDACTED]"

        decided = client.post(f"/api/approvals/{approval['id']}", json={"decision": "approved"})
        assert decided.status_code == 200 and decided.json()["approval"]["status"] == "approved"
        decided_body = decided.json()
        # The same view feeds both levels: a subagent gate, not a Web turn, is resumed.
        assert decided_body["resume_required"] is False
        assert decided_body["approval"]["resume_required"] is False
        finished = wait_until(
            lambda: (lambda row: row if row["status"] == "success" else None)(
                client.get(f"/api/subagents/{run_id}").json()["subagent"]),
            message="approved subagent write",
        )
        assert finished["summary"] == "write complete"
        assert finished["tokens"] == 20 and finished["steps"] == 2
        assert finished["approval_status"] == "approved"
        assert executions == [("approved.txt", "subagent wrote this")]
        assert (tmp_path / "approved.txt").read_text(encoding="utf-8") == "subagent wrote this"

        # A second decision is a conflict; the approved call is never dispatched again.
        again = client.post(f"/api/approvals/{approval['id']}", json={"decision": "approved"})
        assert again.status_code == 409
        for _ in range(3):
            client.get("/api/subagents")
            client.get("/api/subagents?session_id=subagent-write")
            client.get("/api/sessions/subagent-write/subagents")
            client.get(f"/api/subagents/{run_id}")
        assert executions == [("approved.txt", "subagent wrote this")]
        assert len(providers) == 1

    with TestClient(app, base_url="http://127.0.0.1:8080") as refreshed:
        rows = refreshed.get("/api/subagents").json()["subagents"]
        assert len(rows) == 1 and rows[0]["id"] == run_id and rows[0]["status"] == "success"
        assert executions == [("approved.txt", "subagent wrote this")]
        assert len(providers) == 1


def test_subagent_session_approval_denial_reports_no_resume(tmp_path, monkeypatch):
    """A session-scoped decision on a subagent approval never asks for a resume."""

    executions = tracked_writes(monkeypatch)

    def subagent_factory():
        return FakeProvider([
            ModelResponse(tool_calls=[tool_call("write_file",
                                                {"file_path": "session-denied.txt",
                                                 "content": "must not exist"},
                                                "sub-write-session-denied")],
                          finish_reason="tool_calls", tokens=3),
            ModelResponse(content="must not be requested", tokens=1),
        ])

    parent = delegation_provider(final="session denial handled", tools=["write_file"],
                                 call_id="delegate-session-denied")
    with client_for(tmp_path, lambda: parent, subagent_factory=subagent_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a session-scoped denial", "session_id": "subagent-session-denied",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
        }).json()
        run_id = body["subagents"][0]["id"]
        assert body["subagents"][0]["status"] == "waiting_approval"

        pending = client.get(
            "/api/sessions/subagent-session-denied/approvals?pending=1").json()["approvals"]
        assert len(pending) == 1
        approval = pending[0]
        assert approval["run_id"] == run_id and approval["resume_required"] is False

        denied = client.post(
            f"/api/sessions/subagent-session-denied/approvals/{approval['id']}",
            json={"decision": "denied"})
        assert denied.status_code == 200
        payload = denied.json()
        assert payload["approval"]["status"] == "denied"
        # Top-level and nested hints agree: only the parent Web turn is resumable.
        assert payload["resume_required"] is False
        assert payload["approval"]["resume_required"] is False
        # The child run id never belonged to the Web run registry.
        assert client.post(f"/api/runs/{run_id}/resume", json={}).status_code == 404

        finished = wait_until(
            lambda: (lambda row: row if row["status"] == "failed" else None)(
                client.get(f"/api/subagents/{run_id}").json()["subagent"]),
            message="session-denied subagent run",
        )
        assert finished["approval_status"] == "denied"
        assert executions == [] and not (tmp_path / "session-denied.txt").exists()


def test_denied_subagent_write_is_not_dispatched(tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)

    def subagent_factory():
        return FakeProvider([
            ModelResponse(tool_calls=[tool_call("write_file",
                                                {"file_path": "denied-subagent.txt",
                                                 "content": "must not exist"},
                                                "sub-write-denied")],
                          finish_reason="tool_calls", tokens=5),
            ModelResponse(content="must not be requested", tokens=1),
        ])

    parent = delegation_provider(final="denial handled", tools=["write_file"], call_id="delegate-denied")
    with client_for(tmp_path, lambda: parent, subagent_factory=subagent_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a denied write", "session_id": "subagent-denied",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
        }).json()
        row = body["subagents"][0]
        run_id = row["id"]
        assert row["status"] == "waiting_approval"
        approval = client.get("/api/approvals?pending=1").json()["approvals"][0]
        denied = client.post(f"/api/approvals/{approval['id']}", json={"decision": "denied"})
        assert denied.status_code == 200 and denied.json()["approval"]["status"] == "denied"

        finished = wait_until(
            lambda: (lambda row: row if row["status"] == "failed" else None)(
                client.get(f"/api/subagents/{run_id}").json()["subagent"]),
            message="denied subagent run",
        )
        assert finished["summary"] == "subagent tool denied"
        assert finished["approval_status"] == "denied"
        assert finished["tools"] == [{"name": "write_file", "status": "denied"}]
        assert executions == [] and not (tmp_path / "denied-subagent.txt").exists()
        assert body["result"]["success"] is True and body["result"]["response"] == "denial handled"



def test_cancelled_background_subagent_reaches_a_terminal_state(tmp_path):
    release = Event()
    started = Event()

    class BlockingProvider:
        def complete(self, messages, tools):
            started.set()
            release.wait(timeout=10)
            return ModelResponse(content="late answer", tokens=4)

    parent = FakeProvider([
        ModelResponse(tool_calls=[delegate_call("long branch", call_id="delegate-cancel")],
                      finish_reason="tool_calls"),
        ModelResponse(content="cancel handled"),
        ModelResponse(content="cancel handled"),
    ])
    app = create_app(tmp_path, offline=True, fake_provider_factory=lambda: parent,
                     fake_subagent_factory=BlockingProvider)
    executor = ThreadPoolExecutor(max_workers=1)
    with TestClient(app, base_url="http://127.0.0.1:8080") as control, \
            TestClient(app, base_url="http://127.0.0.1:8080") as worker:
        try:
            future = executor.submit(lambda: worker.post("/api/runs", json={
                "prompt": "delegate a cancellable branch", "session_id": "cancel-subagent",
                "tools": ["read_file", DELEGATE_TOOL],
            }))
            assert started.wait(timeout=10)
            row = wait_until(
                lambda: (lambda rows: rows[0] if rows else None)(
                    control.get("/api/subagents?session_id=cancel-subagent").json()["subagents"]),
                message="running subagent row",
            )
            cancelled = control.post(f"/api/subagents/{row['id']}/cancel", json={})
            assert cancelled.status_code == 200
            assert cancelled.json()["subagent"]["id"] == row["id"]
            release.set()
            body = future.result(timeout=15).json()
        finally:
            release.set()
            executor.shutdown(wait=True)

        assert body["result"]["success"] is True and body["result"]["response"] == "cancel handled"
        result = body["subagents"][0]
        assert result["status"] == "cancelled"
        assert result["tokens"] == 4


def test_subagent_approval_timeout_expires_the_pending_record(tmp_path, monkeypatch):
    """A timed-out approval is terminal: it leaves the queue and late decides 409."""

    from app.web import subagents as subagent_module

    polling = Event()
    expire = Event()

    def poll_approval(seconds):
        polling.set()
        time.sleep(seconds)

    monkeypatch.setattr(
        subagent_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: subagent_module.WEB_DELEGATION_POLICY.approval_timeout_seconds
            if expire.is_set() else 0.0,
            sleep=poll_approval,
        ),
    )
    executions = tracked_writes(monkeypatch)

    def subagent_factory():
        return FakeProvider([
            ModelResponse(tool_calls=[tool_call(
                "write_file", {"file_path": "timeout.txt", "content": "late"}, "sub-timeout")],
                finish_reason="tool_calls", tokens=3),
            ModelResponse(content="must not be requested", tokens=1),
        ])

    parent = delegation_provider(final="timeout handled", tools=["write_file"],
                                 call_id="delegate-timeout")
    with client_for(tmp_path, lambda: parent, subagent_factory=subagent_factory) as client:
        try:
            body = client.post("/api/runs", json={
                "prompt": "delegate a slow write", "session_id": "subagent-timeout",
                "tools": ["write_file", DELEGATE_TOOL],
            }).json()
            row = body["subagents"][0]
            run_id, approval_id = row["id"], row["approval_id"]
            assert row["status"] == "waiting_approval" and approval_id
            assert polling.wait(timeout=10)
        finally:
            expire.set()

        finished = wait_until(
            lambda: (lambda item: item if item["status"] in {"success", "failed", "cancelled"}
                     else None)(client.get(f"/api/subagents/{run_id}").json()["subagent"]),
            message="expired subagent run",
        )
        assert finished["status"] == "failed"
        assert finished["approval_status"] == "expired"
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []
        stored = client.get("/api/approvals?session_id=subagent-timeout").json()["approvals"]
        assert [(item["id"], item["status"]) for item in stored] == [(approval_id, "expired")]
        audits = client.get("/api/audit?session_id=subagent-timeout").json()["audits"]
        assert any(item["action"] == "approval_expired" for item in audits)
        assert executions == [] and not (tmp_path / "timeout.txt").exists()

        late = client.post(f"/api/approvals/{approval_id}", json={"decision": "approved"})
        assert late.status_code == 409
        assert executions == [] and not (tmp_path / "timeout.txt").exists()


def test_approval_gate_timeout_is_a_terminal_transition():
    """The background gate leaves no pending row behind when its deadline passes."""

    from app.core.loop.approval_store import ApprovalConflict, ProcessApprovalStore
    from app.core.subagent import DelegationPolicy
    from app.web.subagents import SubagentService

    store = ProcessApprovalStore()
    service = SubagentService(lambda: pytest.fail("no provider is needed for the gate"),
                              approvals=store,
                              policy=DelegationPolicy(approval_timeout_seconds=0.02))
    gate = service._approval_gate("gate-session")
    seen = {}

    decision = gate(run_id="timeout-run", call_id="timeout-call", tool_name="write_file",
                    arguments={"file_path": "x.txt"}, description="write x.txt",
                    on_waiting=lambda approval_id, status: seen.update(id=approval_id))
    assert decision["approved"] is False and decision["status"] == "expired"
    assert seen["id"] and store.get(seen["id"]).status == "expired"
    assert store.list_pending() == []
    with pytest.raises(ApprovalConflict):
        store.decide(seen["id"], "approved", actor="reviewer")


def test_cancelled_gate_closes_the_pending_record_before_a_late_decision():
    """Cancelling a run atomically ends its pending approval (gate-level repro)."""

    from app.core.loop.approval_store import ApprovalConflict, ProcessApprovalStore
    from app.core.subagent import DelegationPolicy
    from app.web.subagents import SubagentService

    store = ProcessApprovalStore()
    service = SubagentService(lambda: pytest.fail("no provider is needed for the gate"),
                              approvals=store,
                              policy=DelegationPolicy(approval_timeout_seconds=60))
    service.store.save_run("cancel-gate-run", "gate-session", status="running")
    gate = service._approval_gate("gate-session")
    waiting, outcome, seen = Event(), {}, {}

    def wait_for_gate():
        outcome["decision"] = gate(
            run_id="cancel-gate-run", call_id="cancel-gate-call", tool_name="write_file",
            arguments={"file_path": "late.txt"}, description="write late.txt",
            on_waiting=lambda approval_id, status: (seen.update(id=approval_id), waiting.set()),
        )

    worker = Thread(target=wait_for_gate, daemon=True)
    worker.start()
    try:
        assert waiting.wait(timeout=5), "gate never queued its approval"
        approval_id = seen["id"]
        assert store.get(approval_id).status == "pending"

        cancelled = service.cancel("cancel-gate-run")
        worker.join(timeout=5)
        assert not worker.is_alive()
    finally:
        worker.join(timeout=5)

    assert cancelled.status == "cancelled"
    assert outcome["decision"]["approved"] is False
    assert outcome["decision"]["status"] == "cancelled"
    assert store.get(approval_id).status == "cancelled"
    assert store.list_pending() == []
    with pytest.raises(ApprovalConflict):
        store.decide(approval_id, "approved", actor="late-reviewer")
    assert store.list_pending() == []


def test_cancelled_subagent_approval_cannot_be_approved_later(tmp_path, monkeypatch):
    """Cancellation atomically closes the pending row; a late approve never dispatches."""

    executions = tracked_writes(monkeypatch)

    def subagent_factory():
        return FakeProvider([
            ModelResponse(tool_calls=[tool_call(
                "write_file", {"file_path": "cancel.txt", "content": "late"}, "sub-cancel-approval")],
                finish_reason="tool_calls", tokens=2),
            ModelResponse(content="must not be requested", tokens=1),
        ])

    parent = delegation_provider(final="cancel approval handled", tools=["write_file"],
                                 call_id="delegate-cancel-approval")
    with client_for(tmp_path, lambda: parent, subagent_factory=subagent_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a cancellable write", "session_id": "subagent-cancel-approval",
            "tools": ["write_file", DELEGATE_TOOL],
        }).json()
        row = body["subagents"][0]
        run_id, approval_id = row["id"], row["approval_id"]
        assert row["status"] == "waiting_approval" and approval_id

        cancelled = client.post(f"/api/subagents/{run_id}/cancel", json={})
        assert cancelled.status_code == 200
        finished = wait_until(
            lambda: (lambda item: item if item["status"] == "cancelled" else None)(
                client.get(f"/api/subagents/{run_id}").json()["subagent"]),
            message="cancelled subagent approval",
        )
        assert finished["approval_status"] == "cancelled"
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []
        stored = client.get("/api/approvals?session_id=subagent-cancel-approval").json()["approvals"]
        assert [(item["id"], item["status"]) for item in stored] == [(approval_id, "cancelled")]
        audits = client.get("/api/audit?session_id=subagent-cancel-approval").json()["audits"]
        assert any(item["action"] == "approval_cancelled" for item in audits)
        assert executions == [] and not (tmp_path / "cancel.txt").exists()

        late = client.post(f"/api/approvals/{approval_id}", json={"decision": "approved"})
        assert late.status_code == 409
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []
        assert executions == [] and not (tmp_path / "cancel.txt").exists()


def test_recursive_directory_read_fences_subpath_write_until_released(tmp_path, monkeypatch):
    """A recursive list holds the subtree: a subpath write waits, then runs exactly once."""

    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "seed.txt").write_text("seed", encoding="utf-8")
    state = {"listing": Event(), "release": Event(), "write": Event(),
             "write_after_release": None}
    executions = []
    original_list = BuiltinTools.list_files
    original_write = BuiltinTools.write_file

    def blocked_list(self, directory):
        state["listing"].set()
        state["release"].wait(timeout=10)
        return original_list(self, directory)

    def tracked_write(self, file_path, content):
        state["write_after_release"] = state["release"].is_set()
        executions.append((file_path, content))
        state["write"].set()
        return original_write(self, file_path, content)

    monkeypatch.setattr(BuiltinTools, "list_files", blocked_list)
    monkeypatch.setattr(BuiltinTools, "write_file", tracked_write)

    def subagent_factory():
        return FakeProvider([
            ModelResponse(tool_calls=[tool_call(
                "write_file", {"file_path": "new/file.txt", "content": "after listing"},
                "sub-tree-write")], finish_reason="tool_calls", tokens=3),
            ModelResponse(content="write complete", tokens=2),
        ])

    parent = FakeProvider([
        ModelResponse(tool_calls=[delegate_call("write under a listed tree", ["write_file"],
                                               "delegate-tree")], finish_reason="tool_calls"),
        ModelResponse(tool_calls=[tool_call("list_files", {"directory": "."}, "parent-list")],
                      finish_reason="tool_calls"),
        ModelResponse(content="tree handled"),
        ModelResponse(content="tree handled"),
    ])
    app = create_app(tmp_path, offline=True, fake_provider_factory=lambda: parent,
                     fake_subagent_factory=subagent_factory)
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        with TestClient(app, base_url="http://127.0.0.1:8080") as control, \
                TestClient(app, base_url="http://127.0.0.1:8080") as worker:
            future = executor.submit(lambda: worker.post("/api/runs", json={
                "prompt": "list the tree while a subagent writes below it",
                "session_id": "subtree-fence",
                "tools": ["list_files", "write_file", DELEGATE_TOOL],
            }))
            assert state["listing"].wait(timeout=10), "recursive listing never started"
            pending = wait_until(
                lambda: control.get("/api/approvals?pending=1").json()["approvals"],
                message="subagent write approval",
            )
            approval = next(row for row in pending if row["tool_name"] == "write_file")
            approved = control.post(f"/api/approvals/{approval['id']}",
                                    json={"decision": "approved"})
            assert approved.status_code == 200
            # Wait until the subagent actually consumed the approval and entered
            # dispatch; the write itself must still be behind the subtree claim.
            wait_until(
                lambda: control.get(f"/api/subagents/{approval['run_id']}")
                .json()["subagent"]["status"] == "running",
                message="approved subagent dispatch",
            )
            assert state["write"].wait(timeout=0.5) is False
            assert executions == []
            state["release"].set()
            body = future.result(timeout=20).json()
    finally:
        state["release"].set()
        executor.shutdown(wait=True)

    assert body["result"]["success"] is True
    assert state["write"].is_set() is True and state["write_after_release"] is True
    assert executions == [("new/file.txt", "after listing")]
    assert (tmp_path / "new" / "file.txt").read_text(encoding="utf-8") == "after listing"
    rows = body["subagents"]
    assert len(rows) == 1 and rows[0]["status"] == "success"


def test_workspace_claims_subtree_fence_disjoint_paths_and_bounded_wait(tmp_path):
    """Recursive reads cover their subtree; peers stay parallel and waits stay bounded."""

    from app.core.subagent.workspace_claims import WorkspaceClaims

    claims = WorkspaceClaims()
    root = tmp_path / "tree"
    inside = root / "new" / "file.txt"
    # ``tree2`` shares the ``tree`` prefix but is a different path component.
    sibling = tmp_path / "tree2" / "file.txt"

    with claims.claim(root, subtree=True, timeout=1):
        # Nested same-thread access (ScopedTools then the parent tool view) must
        # never self-block; disjoint paths stay available in the meantime.
        with claims.claim(inside, timeout=0.2):
            pass
        with claims.claim(sibling, subtree=True, timeout=0.2):
            pass
        assert claims.active_claims() == 1

        results = []
        elapsed = []

        def attempt_descendant():
            started = time.monotonic()
            try:
                with claims.claim(inside, timeout=0.2):
                    results.append("claimed")
            except TimeoutError:
                results.append("timeout")
            finally:
                elapsed.append(time.monotonic() - started)

        worker = Thread(target=attempt_descendant)
        worker.start()
        worker.join(timeout=5)
        assert results == ["timeout"], "a subpath write must wait for the recursive read"
        assert elapsed and elapsed[0] < 2.0, "the wait must be bounded, not infinite"

    # Releasing the recursive read admits the descendant write exactly once.
    with claims.claim(inside, timeout=0.2):
        pass
    assert claims.active_claims() == 0

    # The reverse direction is fenced too: a recursive read cannot start while a
    # descendant target is being read or written by another thread.
    nested = tmp_path / "tree3" / "nested" / "x.txt"
    reverse = []

    def attempt_tree():
        try:
            with claims.claim(tmp_path / "tree3", subtree=True, timeout=0.1):
                reverse.append("claimed")
        except TimeoutError:
            reverse.append("timeout")

    with claims.claim(nested, timeout=0.2):
        worker = Thread(target=attempt_tree)
        worker.start()
        worker.join(timeout=5)
    assert reverse == ["timeout"], "a recursive read must wait for an active descendant"


def test_subagent_result_finishing_during_parent_answer_joins_once(tmp_path):
    """A result that lands while the parent composes its answer still shapes the reply."""

    parent_second_request = Event()
    child_finished = Event()
    started = []

    class ChildProvider:
        def complete(self, messages, tools):
            # Finish only after the parent started generating its first answer,
            # so this result cannot be merged before that model request.
            assert parent_second_request.wait(timeout=10)
            child_finished.set()
            return ModelResponse(content="CHILD_RESULT_MARKER", tokens=4)

    class ParentProvider:
        def __init__(self):
            self.requests = []

        def complete(self, messages, tools):
            self.requests.append(list(messages))
            if len(self.requests) == 1:
                return ModelResponse(tool_calls=[delegate_call("produce the marker",
                                                               call_id="delegate-late")],
                                     finish_reason="tool_calls")
            if len(self.requests) == 2:
                parent_second_request.set()
                assert child_finished.wait(timeout=10)
                return ModelResponse(content="early answer", tokens=2)
            return ModelResponse(content="final answer: CHILD_RESULT_MARKER", tokens=3)

    def subagent_factory():
        started.append(True)
        return ChildProvider()

    parent = ParentProvider()
    with client_for(tmp_path, lambda: parent, subagent_factory=subagent_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a result that lands late", "session_id": "late-merge",
            "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True
        assert body["result"]["response"] == "final answer: CHILD_RESULT_MARKER"
        assert len(parent.requests) == 3
        assert "CHILD_RESULT_MARKER" in json.dumps(parent.requests[2], ensure_ascii=False)
        rows = body["subagents"]
        assert len(rows) == 1 and rows[0]["status"] == "success"
        assert rows[0]["summary"] == "CHILD_RESULT_MARKER"
        assert len(started) == 1
        kinds = [event["kind"] for event in body["events"]]
        assert kinds.count("subagent_started") == 1
        assert kinds.count("subagent_finished") == 1
        assert kinds.count("agent_end") == 1


def test_subagent_result_landing_during_the_closing_join_is_merged(tmp_path):
    """The parent never waits for the child; the closing join still merges it."""

    started = []
    child_started = Event()

    class ChildProvider:
        def complete(self, messages, tools):
            # Still running when the parent's immediate answer arrives, so the
            # only way the result can reach the answer is the closing join.
            child_started.set()
            time.sleep(0.2)
            return ModelResponse(content="LATE_CHILD_MARKER", tokens=4)

    class ParentProvider:
        def __init__(self):
            self.requests = []

        def complete(self, messages, tools):
            self.requests.append(list(messages))
            if len(self.requests) == 1:
                return ModelResponse(tool_calls=[delegate_call("slow branch",
                                                               call_id="delegate-slow")],
                                     finish_reason="tool_calls")
            if len(self.requests) == 2:
                # The child has started and is still sleeping: answer right away
                # so the closing join is the only way its result can be merged.
                assert child_started.wait(timeout=10)
                return ModelResponse(content="premature answer", tokens=2)
            return ModelResponse(content="final answer: LATE_CHILD_MARKER", tokens=3)

    def subagent_factory():
        started.append(True)
        return ChildProvider()

    parent = ParentProvider()
    with client_for(tmp_path, lambda: parent, subagent_factory=subagent_factory) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a slow branch", "session_id": "late-join",
            "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True
        assert body["result"]["response"] == "final answer: LATE_CHILD_MARKER"
        assert len(parent.requests) == 3
        assert "LATE_CHILD_MARKER" in json.dumps(parent.requests[2], ensure_ascii=False)
        rows = body["subagents"]
        assert len(rows) == 1 and rows[0]["status"] == "success"
        assert rows[0]["summary"] == "LATE_CHILD_MARKER"
        assert len(started) == 1
        kinds = [event["kind"] for event in body["events"]]
        assert kinds.count("subagent_started") == 1
        assert kinds.count("subagent_finished") == 1
        assert kinds.count("agent_end") == 1
        # Re-reading the process-local records never re-dispatches the subagent.
        run = client.get(f"/api/runs/{body['result']['run_id']}").json()
        assert run["result"]["response"] == "final answer: LATE_CHILD_MARKER"
        assert [row["summary"] for row in run["subagents"]] == ["LATE_CHILD_MARKER"]
        assert len(started) == 1

"""Opt-in end-to-end acceptance against the real DeepSeek Flash API."""

import asyncio
import json
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn

from app.core.agent import Agent
from app.tools.registry import create_async_builtin_registry, create_builtin_registry
from app.web.providers import DEMO_INITIAL_CONTENT, open_provider
from app.web.server import create_app

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_DEEPSEEK_LIVE_TESTS") != "1",
    reason="online DeepSeek tests are opt-in",
)


@contextmanager
def _serve(app):
    """Run the real ASGI app on loopback so an approval can arrive mid-stream."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    sock.setblocking(False)
    host, port = sock.getsockname()
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    base_url = f"http://{host}:{port}"
    deadline = time.monotonic() + 5
    try:
        while True:
            try:
                with httpx.Client(base_url=base_url, timeout=0.25) as client:
                    client.get("/api/config").raise_for_status()
                break
            except (httpx.ConnectError, httpx.ReadTimeout):
                if time.monotonic() >= deadline:
                    raise RuntimeError("web test server did not start")
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()


def _events(client, run_id):
    headers = {"Accept": "text/event-stream"}
    with client.stream("GET", f"/api/runs/{run_id}/events", headers=headers, timeout=45) as response:
        assert response.status_code == 200
        event_name, event_id, data = None, None, []
        for line in response.iter_lines():
            if line == "":
                if data:
                    event = json.loads("\n".join(data))
                    event["_sse_event"] = event_name
                    event["_sse_id"] = event_id
                    yield event
                event_name, event_id, data = None, None, []
            elif line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("id:"):
                event_id = line[3:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())


def _assert_event_contract(events, run_id):
    previous_seq = 0
    for event in events:
        assert {"type", "session_id", "seq", "payload", "created_at"} <= event.keys()
        assert event["session_id"] == run_id
        assert isinstance(event["seq"], int) and event["seq"] > previous_seq
        assert event["_sse_id"] == str(event["seq"])
        assert event["_sse_event"] == event["type"]
        assert isinstance(event["created_at"], int)
        previous_seq = event["seq"]


def test_deepseek_live_web_tools_and_rollback():
    app = create_app()
    marker = f"已确认-{uuid4().hex[:8]}"
    prompt = (
        "请按顺序实际调用工具。先用 list_files 列出当前目录，再用 read_file 读取 notes.txt。"
        f"随后用 write_file 将 notes.txt 的完整内容改成【{marker}】，不要包含方括号或换行。"
        "本次是单 Agent 验收，只调用以上三个工具。write_file 只传 file_path 和 content。"
        "等写入成功后用中文报告，只写入这一次。"
    )
    with _serve(app) as base_url, httpx.Client(base_url=base_url) as client:
        task = {
            "prompt": prompt, "mode": "approval", "provider": "deepseek-flash",
        }
        headers = {"Idempotency-Key": uuid4().hex}

        def submit():
            with httpx.Client(base_url=base_url) as submitter:
                return submitter.post("/api/runs", json=task, headers=headers).raise_for_status().json()["run_id"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            submissions = [pool.submit(submit), pool.submit(submit)]
            first, second = (submission.result() for submission in submissions)
        assert first == second
        run_id = first
        conflict = client.post("/api/runs", json={**task, "mode": "full"}, headers=headers)
        assert conflict.status_code == 409
        assert set(app.state.run_manager.runs) == {run_id}
        root = f"/api/runs/{run_id}"
        events = []
        approved_call = None
        with closing(_events(client, run_id)) as stream:
            for event in stream:
                events.append(event)
                if event["type"] != "approval_required":
                    continue
                request = event["payload"]
                assert approved_call is None and request["tool_name"] == "write_file"
                assert request["arguments"] == {"file_path": "notes.txt", "content": marker}
                completed = [item["payload"] for item in events if item["type"] == "tool_end"]
                assert [item["name"] for item in completed] == ["list_files", "read_file"]
                assert all(item["status"] == "success" for item in completed)
                assert "notes.txt" in completed[0]["result"]["files"]
                assert completed[1]["result"] == DEMO_INITIAL_CONTENT
                workspace = app.state.run_manager.runs[run_id].workspace
                target = Path(workspace.name) / "notes.txt"
                assert target.read_text(encoding="utf-8") == DEMO_INITIAL_CONTENT
                assert client.get(f"{root}/rollback").raise_for_status().json()["ready"] is False
                client.post(
                    f"{root}/approvals/{request['approval_id']}", json={"decision": "approved"},
                ).raise_for_status()
                approved_call = request["call_id"]

        assert events and events[-1]["type"] == "turn_completed", events[-1] if events else []
        assert events[-1]["payload"]["tokens"] > 0 and approved_call
        _assert_event_contract(events, run_id)
        assert {
            event["payload"]["provider"] for event in events if event["type"] == "model_request"
        } == {"deepseek-flash"}
        proposed_ids = {
            call["id"] for event in events if event["type"] == "model_response"
            for call in event["payload"]["tool_calls"]
        }
        tool_ids = {event["payload"]["call_id"] for event in events if event["type"] == "tool_end"}
        assert tool_ids and tool_ids <= proposed_ids
        writes = [
            event["payload"] for event in events
            if event["type"] == "tool_end" and event["payload"]["name"] == "write_file"
        ]
        assert [(write["call_id"], write["status"]) for write in writes] == [(approved_call, "success")]
        assert target.read_bytes() == marker.encode("utf-8")
        rollback_url = f"{root}/rollback"
        status = client.get(rollback_url).raise_for_status().json()
        assert status["ready"] and status["checkpoint"]["call_id"] == approved_call
        assert status["preview"] == {"status": "success", "file_path": "notes.txt", "action": "restore"}
        change_url = writes[0]["result"]["change_url"]
        assert status["checkpoint"]["change_url"] == change_url
        change_api_url = f"/api{change_url}"
        change = client.get(change_api_url).raise_for_status().json()
        assert change["file_path"] == "notes.txt"
        assert change["call_id"] == approved_call
        assert (change["added"], change["removed"]) == (1, 1)
        assert [
            (row["kind"], row["old_line"], row["new_line"], row["text"])
            for row in change["rows"]
        ] == [("removed", 1, None, "待讨论"), ("added", None, 1, marker)]
        change_page = client.get(change_url).raise_for_status()
        assert 'class="removed"' in change_page.text and 'class="added"' in change_page.text
        assert "text/html" in change_page.headers["content-type"]
        assert marker in change_page.text
        written = target.stat()
        assert target.read_bytes() == marker.encode("utf-8")
        request = {"checkpoint_id": status["checkpoint"]["id"]}

        external = b"editing outside this run"
        target.write_bytes(external)
        status = client.get(rollback_url).raise_for_status().json()
        assert not status["ready"] and status["preview"]["code"] == "rollback_conflict"
        blocked = client.post(rollback_url, json=request).raise_for_status().json()["event"]["payload"]
        assert blocked["reverted"] == [] and blocked["failed"][0][0] == approved_call
        assert target.read_bytes() == external
        target.write_bytes(marker.encode("utf-8"))
        os.utime(target, ns=(written.st_atime_ns, written.st_mtime_ns))

        event = client.post(rollback_url, json=request).raise_for_status().json()["event"]
        assert event["type"] == "rollback_performed"
        assert event["payload"]["reverted"] == [approved_call]
        assert event["payload"]["failed"] == []
        assert event["payload"]["restored_content"] == DEMO_INITIAL_CONTENT
        assert client.post(rollback_url, json=request).status_code == 409
        assert client.get(change_api_url).raise_for_status().json() == change

        records = client.get(f"{root}/audit").raise_for_status().json()["records"]
        actions = [record["action"] for record in records]
        assert actions.index("approval_required") < actions.index("approval_decided") < actions.index("checkpoint_created")
        assert actions[-1] == "rollback_performed"
        write_record = next(record for record in records if record["action"] == "tool_end"
                            and record["detail"]["call_id"] == approved_call)
        assert write_record["detail"]["change_url"] == change_url
        print(f"DeepSeek Flash Web: duplicate requests shared one run; {marker} written, "
              "rollback preview detected external change, and restoration was audited.")


def test_deepseek_live_cli_process_tools(tmp_path):
    marker = uuid4().hex[:8]
    command_output = f"command-{marker}"
    script_output = f"python-{marker}"
    (tmp_path / "verify.py").write_text("import sys\nprint(sys.argv[1])\n", encoding="utf-8")
    expected = [
        ("execute_command", {"command": [sys.executable, "-c", f"print({command_output!r})"]}),
        ("run_python", {"file_path": "verify.py", "args": [script_output]}),
    ]
    approvals = []

    class ExactApproval:
        def approve(self, request):
            call = (request.tool_name, request.arguments)
            if len(approvals) == len(expected) or call != expected[len(approvals)]:
                return False
            approvals.append(call)
            return True

    prompt = (
        "请实际依次执行两次只输出文字的工具调用。严格使用这些 JSON 参数。"
        f"第一个工具 execute_command，参数为 {json.dumps(expected[0][1], ensure_ascii=False)}。"
        f"第二个工具 run_python，参数为 {json.dumps(expected[1][1], ensure_ascii=False)}。"
        "收到两次真实输出后再回答，只执行这两次调用。"
    )
    registry = create_builtin_registry(tmp_path, ExactApproval())
    with open_provider("deepseek-flash") as provider:
        result = Agent(provider, registry).run_agent(prompt, max_iterations=5)

    assert result["success"], result["error"]
    assert result["tokens"] > 0
    assert approvals == expected
    runs = [event for event in result["trace"] if event["kind"] == "tool_end"]
    assert [event["name"] for event in runs] == [name for name, _ in expected]
    for event, output in zip(runs, [command_output, script_output], strict=True):
        assert event["status"] == "success"
        assert event["result"]["result"] == {"returncode": 0, "stdout": f"{output}\n", "stderr": ""}
    print(f"DeepSeek Flash CLI: execute_command → {command_output}, run_python → {script_output}.")


def test_deepseek_live_team_search_and_versioned_edit():
    app = create_app()
    marker = f"已复核-{uuid4().hex[:8]}"
    prompt = (
        "请两名顾问各自用 search_text 查找「待讨论」，只给建议。"
        "主 Agent 请实际用 search_text 定位「待讨论」，再用 read_file_lines 读取 notes.txt 第一行，"
        "然后用 read_file_version 获取 notes.txt 的文件版本，"
        f"再用 replace_text 将唯一的「待讨论」替换成「{marker}」，保留其余内容。"
        "等这次写入完成后直接报告，不要再次写入。"
    )
    with _serve(app) as base_url, httpx.Client(base_url=base_url) as client:
        response = client.post("/api/runs", json={
            "prompt": prompt, "mode": "approval", "provider": "deepseek-flash", "team": True,
        }).raise_for_status()
        run_id = response.json()["run_id"]
        root = f"/api/runs/{run_id}"
        events = []
        approved = False
        with closing(_events(client, run_id)) as stream:
            for event in stream:
                events.append(event)
                if event["type"] != "approval_required":
                    continue
                request = event["payload"]
                assert not approved and request["tool_name"] == "replace_text"
                observations = {item["payload"]["name"]: item["payload"]["result"] for item in events
                                if item["type"] == "tool_end" and item["payload"]["status"] == "success"}
                assert observations["search_text"]["matches"][0]["file_path"] == "notes.txt"
                assert observations["read_file_lines"]["lines"] == [
                    {"line": 1, "text": "待讨论", "clipped": False},
                ]
                version = observations["read_file_version"]["version"]
                assert request["arguments"] == {
                    "file_path": "notes.txt", "old_text": "待讨论", "new_text": marker, "expected_version": version,
                }
                workspace = app.state.run_manager.runs[run_id].workspace
                target = Path(workspace.name) / "notes.txt"
                original = target.read_bytes()
                client.post(
                    f"{root}/approvals/{request['approval_id']}", json={"decision": "approved"},
                ).raise_for_status()
                approved = True

        assert events[-1]["type"] == "turn_completed" and approved, events[-1]
        assert target.read_bytes() == original.replace("待讨论".encode(), marker.encode())
        advisers = {item["payload"]["run_id"] for item in events if item["type"] == "subagent_started"}
        assert len(advisers) == 2
        records = client.get(f"{root}/audit").raise_for_status().json()["records"]
        reads = [row["detail"] for row in records if row["action"] == "subagent_tool_finished"]
        assert {row["run_id"] for row in reads if row["status"] == "success"} == advisers
        assert all(row["tool_name"] in {
            "search_text", "read_file_lines", "read_file_version", "read_file", "list_files",
        } for row in reads)

        checkpoint = client.get(f"{root}/rollback").raise_for_status().json()["checkpoint"]
        change = client.get(f"/api{checkpoint['change_url']}").raise_for_status().json()
        assert [row["text"] for row in change["rows"]] == ["待讨论", marker]
        rolled_back = client.post(f"{root}/rollback", json={"checkpoint_id": checkpoint["id"]})
        payload = rolled_back.raise_for_status().json()["event"]["payload"]
        assert payload["reverted"] == [checkpoint["call_id"]]
        assert payload["restored_content"] == DEMO_INITIAL_CONTENT
        print(f"DeepSeek Flash team: 2 advisers inspected files, replace_text wrote {marker}, rollback restored original.")


@pytest.mark.parametrize("shared_file", [True, False], ids=["same-file-conflict", "different-files"])
async def test_deepseek_live_concurrent_writers(tmp_path, shared_file):
    registries = [create_async_builtin_registry(tmp_path) for _ in range(2)]
    paths = ("shared.txt", "shared.txt") if shared_file else ("a.txt", "b.txt")
    original = "状态：待讨论\r\n保留这一行\n".encode("utf-8")
    for name in set(paths):
        (tmp_path / name).write_bytes(original)
    markers = [f"方案-{uuid4().hex[:8]}" for _ in paths]

    async def propose(registry, name, marker):
        schemas = [item for item in registry.schemas
                   if item["function"]["name"] in {"read_file_version", "replace_text"}]
        messages = [
            {"role": "system", "content": (
                "首轮只调用 read_file_version。收到工具结果后，只调用一次 replace_text，"
                "把刚得到的 version 原样填入 expected_version。不要直接用文字描述。"
            )},
            {"role": "user", "content": f"把 {name} 的「待讨论」替换成「{marker}」，保留其余内容。"},
        ]

        async def complete(tool_name):
            def request_model():
                with open_provider("deepseek-flash") as provider:
                    return provider.complete(messages, schemas)

            result = await asyncio.to_thread(request_model)
            assert result.tokens > 0 and len(result.tool_calls) == 1, result.content
            call = result.tool_calls[0]
            assert call.name == tool_name
            return result, call

        response, read = await complete("read_file_version")
        arguments = json.loads(read.arguments)
        assert arguments == {"file_path": name}
        snapshot = await registry.execute(read.id, read.name, arguments)
        assert snapshot.status == "success"
        assistant = {"role": "assistant", "content": response.content, "tool_calls": [read.to_message()]}
        if response.reasoning_content is not None:
            assistant["reasoning_content"] = response.reasoning_content
        messages.extend([assistant, {
            "role": "tool", "tool_call_id": read.id, "content": json.dumps(snapshot.to_dict(), ensure_ascii=False),
        }])
        _, edit = await complete("replace_text")
        arguments = json.loads(edit.arguments)
        assert arguments == {
            "file_path": name, "old_text": "待讨论", "new_text": marker, "expected_version": snapshot.data["version"],
        }
        return edit.id, edit.name, arguments

    proposals = await asyncio.gather(*(
        propose(registry, name, marker) for registry, name, marker in zip(registries, paths, markers, strict=True)
    ))
    results = await asyncio.gather(*(
        registry.execute(*proposal) for registry, proposal in zip(registries, proposals, strict=True)
    ))
    assert [result.status for result in results].count("success") == (1 if shared_file else 2)
    for registry, result, name, marker in zip(registries, results, paths, markers, strict=True):
        if result.status == "error":
            assert result.data["code"] == "version_conflict" and result.receipt is None
        else:
            assert (tmp_path / name).read_bytes() == original.replace("待讨论".encode(), marker.encode())
            assert (await registry.get("replace_text").rollback(result.receipt)).status == "success"
            assert (tmp_path / name).read_bytes() == original
    print(f"Two DeepSeek Flash proposals on {'one file' if shared_file else 'two files'}: "
          f"{[result.status for result in results]}.")

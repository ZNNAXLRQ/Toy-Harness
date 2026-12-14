"""SQLite checkpoints and reversible Web writes.

The suite exercises the real FastAPI app, the real SQLite store and the real
file tool.  It never opens a window or a foreground interactive process.
"""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.state.persistence.store import SqliteStore
from app.tools.builtin import BuiltinTools
from app.tools.file_write import FileWrite
from app.tools.workspace import Workspace
from app.web.api import create_app
from app.web.subagents import DELEGATE_TOOL

BASE_URL = "http://127.0.0.1:8080"


def make_client(root, database, *, factory=None, subagent_factory=None):
    return TestClient(
        create_app(root, offline=True, fake_provider_factory=factory,
                   fake_subagent_factory=subagent_factory,
                   database_path=database),
        base_url=BASE_URL,
    )


def tool_call(name, arguments, call_id):
    return ToolCall(call_id, name, json.dumps(arguments, ensure_ascii=False))


def write_provider(*writes, final="write finished"):
    calls = [
        tool_call("write_file", {"file_path": path, "content": content}, call_id)
        for (path, content, call_id) in writes
    ]
    return FakeProvider([
        ModelResponse(tool_calls=calls, finish_reason="tool_calls", tokens=1),
        ModelResponse(content=final, tokens=1),
    ])


def provider_factory(*providers):
    """Return a callable that hands out each scripted provider exactly once."""
    queue = list(providers)

    def factory():
        if not queue:
            raise AssertionError("fake provider script exhausted")
        return queue.pop(0)

    return factory


def create_session(client, session_id):
    response = client.post("/api/runs", json={
        "prompt": "prepare", "session_id": session_id, "tools": ["read_file"],
    })
    assert response.status_code == 200, response.text
    assert response.json()["result"]["success"] is True, response.text
    return session_id


def checkpoint(client, session_id, description="before"):
    response = client.post(f"/api/sessions/{session_id}/checkpoints",
                           json={"description": description})
    assert response.status_code == 200, response.text
    return response.json()["checkpoint"]


def preview(client, session_id, checkpoint_id):
    return client.get(f"/api/sessions/{session_id}/checkpoints/"
                      f"{checkpoint_id}/preview")


def rollback(client, session_id, checkpoint_id):
    return client.post(f"/api/sessions/{session_id}/checkpoints/"
                       f"{checkpoint_id}/rollback", json={})


def test_restart_preview_reverse_rollback_and_repeated_request(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "notes.txt"
    target.write_text("original\n", encoding="utf-8")
    database = tmp_path / "rollback.db"
    secret = "sk-rollback-secret-0123456789"

    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        write_provider(("notes.txt", f"tool version {secret}\n", "write-1")),
    )
    with make_client(root, database, factory=factory) as client:
        session_id = create_session(client, "rollback-session")
        point = checkpoint(client, session_id, "before writing notes")
        started = client.post("/api/runs", json={
            "prompt": "write the note", "session_id": session_id,
            "tools": ["write_file"], "permission": "workspace_write",
        })
        assert started.status_code == 200, started.text
        assert started.json()["result"]["success"] is True, started.text
        assert target.read_text(encoding="utf-8") == f"tool version {secret}\n"

        listed = client.get(f"/api/sessions/{session_id}/checkpoints")
        assert listed.status_code == 200
        rows = listed.json()["checkpoints"]
        assert {row["id"] for row in rows} >= {point["id"]}
        automatic = [row for row in rows if row["kind"] == "write"]
        assert len(automatic) == 1
        assert automatic[0]["target"] == "notes.txt"
        assert automatic[0]["tool_name"] == "write_file"
        assert "state_json" not in automatic[0]
        assert secret not in listed.text

        body = preview(client, session_id, point["id"])
        assert body.status_code == 200, body.text
        plan = body.json()
        assert plan["can_execute"] is True
        assert plan["counts"]["ready"] == 1
        assert plan["items"][0]["status"] == "ready"
        assert plan["items"][0]["file_path"] == "notes.txt"
        assert plan["items"][0]["action"] == "restore"
        assert secret not in body.text and "original" not in body.text
        assert "receipt" not in body.text
        alias = client.get(f"/api/sessions/{session_id}/rollback",
                           params={"checkpoint_id": point["id"]})
        assert alias.status_code == 200
        assert alias.json()["counts"]["ready"] == 1

    # A new app against the same SQLite file is a process restart.
    with make_client(root, database) as client:
        detail = client.get(f"/api/sessions/{session_id}").json()
        assert [message["role"] for message in detail["messages"]] == [
            "user", "assistant", "user", "assistant", "tool", "assistant"]
        assert detail["tool_calls"][0]["tool_name"] == "write_file"

        body = preview(client, session_id, point["id"])
        assert body.status_code == 200, body.text
        assert body.json()["counts"]["ready"] == 1
        assert "receipt" not in body.text and "original" not in body.text

        executed = rollback(client, session_id, point["id"])
        assert executed.status_code == 200, executed.text
        result = executed.json()
        assert result["ok"] is True
        assert result["counts"] == {"reverted": 1, "failed": 0, "skipped": 0, "ready": 0}
        assert result["results"][0]["action_id"]
        assert result["results"][0]["status"] == "reverted"
        assert target.read_text(encoding="utf-8") == "original\n"
        assert secret not in executed.text and "original" not in executed.text
        assert "receipt" not in executed.text

        repeated = rollback(client, session_id, point["id"])
        assert repeated.status_code == 200, repeated.text
        again = repeated.json()
        assert again["counts"]["reverted"] == 0
        assert again["counts"]["skipped"] == 1
        assert again["skipped"][0][1] == "already_reverted"
        assert target.read_text(encoding="utf-8") == "original\n"

        audits = client.get(f"/api/sessions/{session_id}/audit").json()["audits"]
        rollback_audits = [row for row in audits
                           if row["action"] == "rollback_performed"]
        assert len(rollback_audits) == 2
        assert all(result["rollback_id"] in row["detail"]
                   for row, result in zip(rollback_audits, [result, again]))
        assert "action_id" in rollback_audits[0]["detail"]
        assert "receipt" not in rollback_audits[0]["detail"]
        assert "original" not in rollback_audits[0]["detail"]
        assert secret not in json.dumps(rollback_audits)

        # The chat and history are preserved; rollback only compensated files.
        assert [row["role"] for row in client.get(
            f"/api/sessions/{session_id}/messages").json()["messages"]] == [
            "user", "assistant", "user", "assistant", "tool", "assistant"]
        events = client.get(f"/api/sessions/{session_id}/events/history",
                            params={"limit": 1000}).json()["events"]
        assert sum(1 for event in events
                   if event["kind"] == "rollback_performed") == 2


def test_consecutive_same_file_writes_are_reverted_in_reverse_order(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "notes.txt"
    target.write_text("base\n", encoding="utf-8")
    database = tmp_path / "reverse.db"

    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        write_provider(
            ("notes.txt", "one\n", "write-1"),
            ("notes.txt", "two\n", "write-2"),
        ),
    )
    with make_client(root, database, factory=factory) as client:
        session_id = create_session(client, "reverse-session")
        point = checkpoint(client, session_id, "before both writes")
        started = client.post("/api/runs", json={
            "prompt": "write twice", "session_id": session_id,
            "tools": ["write_file"], "permission": "workspace_write",
        })
        assert started.status_code == 200, started.text
        assert started.json()["result"]["success"] is True, started.text
        assert target.read_text(encoding="utf-8") == "two\n"

        rows = client.get(f"/api/sessions/{session_id}/checkpoints").json()["checkpoints"]
        assert len([row for row in rows if row["kind"] == "write"]) == 2

        plan = preview(client, session_id, point["id"]).json()
        assert plan["counts"]["ready"] == 2
        assert {item["file_path"] for item in plan["items"]} == {"notes.txt"}

        executed = rollback(client, session_id, point["id"]).json()
        assert executed["counts"] == {"reverted": 2, "failed": 0, "skipped": 0, "ready": 0}
        # Forward order would leave "one\n": the first receipt would conflict
        # with "two\n", then only the older write could be restored.
        assert target.read_text(encoding="utf-8") == "base\n"
        assert executed["results"][0]["status"] == "reverted"
        assert executed["results"][1]["status"] == "reverted"


def test_pending_read_only_and_denied_operations_create_no_rollbackable_write(
        tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "approval.db"
    observed = []
    original_write = BuiltinTools.write_file

    def tracked(self, file_path, content):
        with sqlite3.connect(database) as db:
            checkpoints = db.execute(
                "SELECT count(*) FROM checkpoints WHERE session_id=? AND "
                "description LIKE 'before write%'", ("approval-session",)).fetchone()[0]
            prepared = db.execute(
                "SELECT count(*) FROM compensations WHERE session_id=? AND "
                "status='prepared'", ("approval-session",)).fetchone()[0]
        observed.append((checkpoints, prepared))
        return original_write(self, file_path, content)

    monkeypatch.setattr(BuiltinTools, "write_file", tracked)
    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        write_provider(("approved.txt", "approved\n", "write-1")),
        write_provider(("denied.txt", "denied\n", "write-2")),
    )
    with make_client(root, database, factory=factory) as client:
        session_id = create_session(client, "approval-session")
        point = checkpoint(client, session_id, "before approval")

        started = client.post("/api/runs", json={
            "prompt": "write with approval", "session_id": session_id,
            "tools": ["write_file"], "permission": "read_only",
        })
        assert started.status_code == 200, started.text
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        approval = body["pending_approval"]
        # Nothing ran and no write checkpoint exists while approval is pending.
        assert observed == [] and not (root / "approved.txt").exists()
        rows = client.get(f"/api/sessions/{session_id}/checkpoints").json()["checkpoints"]
        assert not [row for row in rows if row["kind"] == "write"]
        assert preview(client, session_id, point["id"]).json()["items"] == []

        decided = client.post(f"/api/approvals/{approval['id']}",
                              json={"decision": "approved", "actor": "reviewer"})
        assert decided.status_code == 200
        resumed = client.post(f"/api/runs/{body['result']['run_id']}/resume", json={})
        assert resumed.status_code == 200 and resumed.json()["result"]["success"] is True
        # The checkpoint and prepared row existed before the tool ran.
        assert observed == [(1, 1)]
        assert (root / "approved.txt").read_text(encoding="utf-8") == "approved\n"
        rows = client.get(f"/api/sessions/{session_id}/checkpoints").json()["checkpoints"]
        assert len([row for row in rows if row["kind"] == "write"]) == 1
        plan = preview(client, session_id, point["id"]).json()
        assert plan["counts"]["ready"] == 1

        denied_run = client.post("/api/runs", json={
            "prompt": "deny this write", "session_id": session_id,
            "tools": ["write_file"], "permission": "read_only",
        })
        assert denied_run.status_code == 200
        denied = denied_run.json()
        assert denied["run_status"] == "waiting_approval"
        assert client.post(f"/api/approvals/{denied['pending_approval']['id']}",
                           json={"decision": "denied"}).status_code == 200
        result = client.post(f"/api/runs/{denied['result']['run_id']}/resume", json={})
        assert result.status_code == 403
        assert observed == [(1, 1)]
        assert not (root / "denied.txt").exists()
        rows = client.get(f"/api/sessions/{session_id}/checkpoints").json()["checkpoints"]
        assert len([row for row in rows if row["kind"] == "write"]) == 1


def test_external_change_is_not_overwritten_and_partial_failure_is_reported(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    first, second = root / "first.txt", root / "second.txt"
    first.write_text("first base\n", encoding="utf-8")
    second.write_text("second base\n", encoding="utf-8")
    database = tmp_path / "partial.db"

    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        write_provider(
            ("first.txt", "first tool\n", "write-1"),
            ("second.txt", "second tool\n", "write-2"),
        ),
    )
    with make_client(root, database, factory=factory) as client:
        session_id = create_session(client, "partial-session")
        point = checkpoint(client, session_id, "before two writes")
        started = client.post("/api/runs", json={
            "prompt": "write both", "session_id": session_id,
            "tools": ["write_file"], "permission": "workspace_write",
        })
        assert started.status_code == 200 and started.json()["result"]["success"] is True
        assert first.read_text(encoding="utf-8") == "first tool\n"
        assert second.read_text(encoding="utf-8") == "second tool\n"

        first.write_text("external edit\n", encoding="utf-8")

        plan = preview(client, session_id, point["id"]).json()
        by_path = {item["file_path"]: item for item in plan["items"]}
        assert by_path["first.txt"]["status"] == "conflict"
        assert by_path["second.txt"]["status"] == "ready"
        assert plan["counts"]["conflict"] == 1 and plan["counts"]["ready"] == 1

        executed = rollback(client, session_id, point["id"]).json()
        assert executed["ok"] is False
        assert executed["counts"]["reverted"] == 1
        assert executed["counts"]["failed"] == 1
        assert executed["failed"][0][1] == "rollback_conflict"
        assert first.read_text(encoding="utf-8") == "external edit\n"
        assert second.read_text(encoding="utf-8") == "second base\n"

        # Retrying skips the completed write and still refuses the external edit.
        repeated = rollback(client, session_id, point["id"]).json()
        assert repeated["counts"]["reverted"] == 0
        assert repeated["counts"]["skipped"] == 1
        assert repeated["skipped"][0][1] == "already_reverted"
        assert repeated["counts"]["failed"] == 1
        assert first.read_text(encoding="utf-8") == "external edit\n"

        audits = client.get(f"/api/sessions/{session_id}/audit").json()["audits"]
        rolled = [row for row in audits if row["action"] == "rollback_performed"]
        assert len(rolled) == 2
        assert "rollback_conflict" in rolled[0]["detail"]
        assert "already_reverted" in rolled[1]["detail"]
        assert "external edit" not in json.dumps(rolled)


def test_crash_gap_is_classified_without_retrying_the_write(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    changed = root / "changed.txt"
    changed.write_text("before crash\n", encoding="utf-8")
    untouched = root / "untouched.txt"
    untouched.write_text("untouched\n", encoding="utf-8")
    database = tmp_path / "crash.db"
    writer = FileWrite(Workspace(root))

    async def prepare():
        store = SqliteStore(database, workspace=root)
        changed_id = (await store.create_session(title="changed")).id
        untouched_id = (await store.create_session(title="untouched")).id
        changed_before = writer.prepare("changed.txt").data["version"]
        untouched_before = writer.prepare("untouched.txt").data["version"]

        def state(target, version):
            return json.dumps({
                "kind": "write", "call_id": "run-x:call-1",
                "tool_name": "write_file", "target": target,
                "before_version": version, "before_exists": True,
            }, ensure_ascii=False)

        changed_point = await store.start_write(
            changed_id, compensation_id="comp-changed", run_id="run-x",
            call_id="run-x:changed", tool_name="write_file",
            target="changed.txt", pre_version=changed_before,
            state_json=state("changed.txt", changed_before),
            description="before write changed.txt")
        untouched_point = await store.start_write(
            untouched_id, compensation_id="comp-untouched", run_id="run-x",
            call_id="run-x:untouched", tool_name="write_file",
            target="untouched.txt", pre_version=untouched_before,
            state_json=state("untouched.txt", untouched_before),
            description="before write untouched.txt")
        return changed_id, changed_point[0].id, untouched_id, untouched_point[0].id

    changed_id, changed_point, untouched_id, untouched_point = asyncio.run(prepare())
    # The process died after the checkpoint but before the observation.  One
    # target changed, which cannot be proven to be our write.
    changed.write_text("someone changed this\n", encoding="utf-8")

    with make_client(root, database) as client:
        plan = preview(client, changed_id, changed_point).json()
        assert plan["items"][0]["status"] == "unknown"
        assert plan["items"][0]["code"] == "unverified_write"
        assert plan["can_execute"] is False
        result = rollback(client, changed_id, changed_point).json()
        assert result["counts"] == {"reverted": 0, "failed": 0, "skipped": 1, "ready": 0}
        assert result["skipped"][0][1] == "unverified_write"
        assert changed.read_text(encoding="utf-8") == "someone changed this\n"

        untouched_plan = preview(client, untouched_id, untouched_point).json()
        assert untouched_plan["items"][0]["status"] == "not_applied"
        untouched_result = rollback(client, untouched_id, untouched_point).json()
        assert untouched_result["counts"]["skipped"] == 1
        assert untouched_result["skipped"][0][1] == "not_applied"
        assert untouched.read_text(encoding="utf-8") == "untouched\n"

        with sqlite3.connect(database) as db:
            statuses = dict(db.execute(
                "SELECT id,status FROM compensations").fetchall())
        assert statuses == {"comp-changed": "unknown", "comp-untouched": "not_applied"}


def test_cross_session_checkpoints_and_active_turns_are_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "notes.txt"
    target.write_text("base\n", encoding="utf-8")
    database = tmp_path / "isolation.db"

    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready a")]),
        FakeProvider([ModelResponse(content="ready b")]),
        write_provider(("notes.txt", "tool\n", "write-1")),
        write_provider(("notes.txt", "must not run\n", "write-2")),
    )
    with make_client(root, database, factory=factory) as client:
        first = create_session(client, "session-a")
        second = create_session(client, "session-b")
        first_point = checkpoint(client, first, "a boundary")
        second_point = checkpoint(client, second, "b boundary")

        crossed = preview(client, second, first_point["id"])
        assert crossed.status_code == 409
        assert crossed.json()["error"] == "checkpoint_session_mismatch"
        refused = rollback(client, second, first_point["id"])
        assert refused.status_code == 409

        started = client.post("/api/runs", json={
            "prompt": "write a", "session_id": first,
            "tools": ["write_file"], "permission": "workspace_write",
        })
        assert started.status_code == 200 and started.json()["result"]["success"] is True
        assert target.read_text(encoding="utf-8") == "tool\n"

        # A live turn in the same session blocks preview and execution.
        pending = client.post("/api/runs", json={
            "prompt": "pending write", "session_id": first,
            "tools": ["write_file"], "permission": "read_only",
        }).json()
        assert pending["run_status"] == "waiting_approval"
        # Preview remains a safe read model; execution must refuse the live turn.
        live_preview = preview(client, first, first_point["id"])
        assert live_preview.status_code == 200
        assert live_preview.json()["counts"]["ready"] == 1
        blocked = rollback(client, first, first_point["id"])
        assert blocked.status_code == 409
        assert blocked.json()["error"] == "active_turn"

        assert client.post(f"/api/approvals/{pending['pending_approval']['id']}",
                           json={"decision": "denied"}).status_code == 200
        client.post(f"/api/runs/{pending['result']['run_id']}/resume", json={})

        restored = rollback(client, first, first_point["id"]).json()
        assert restored["counts"]["reverted"] == 1
        assert target.read_text(encoding="utf-8") == "base\n"

        empty = rollback(client, second, second_point["id"]).json()
        assert empty["counts"] == {"reverted": 0, "failed": 0, "skipped": 0, "ready": 0}
        assert empty["ok"] is True

        first_audits = client.get(f"/api/sessions/{first}/audit").json()["audits"]
        second_audits = client.get(f"/api/sessions/{second}/audit").json()["audits"]
        first_rollbacks = [row for row in first_audits
                           if row["action"] == "rollback_performed"]
        second_rollbacks = [row for row in second_audits
                            if row["action"] == "rollback_performed"]
        assert len(first_rollbacks) == 1
        assert first_point["id"] in first_rollbacks[0]["detail"]
        # The empty rollback of B is audited on B only; the rejected cross-session
        # attempts wrote nothing at all.
        assert len(second_rollbacks) == 1
        assert second_point["id"] in second_rollbacks[0]["detail"]
        assert first_point["id"] not in second_rollbacks[0]["detail"]


def test_tool_error_after_file_write_is_unknown_and_not_replayed(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "halfway.txt"
    database = tmp_path / "halfway.db"
    original_write = BuiltinTools.write_file

    def crash_after_write(self, file_path, content):
        result = original_write(self, file_path, content)
        raise RuntimeError("simulated crash after the filesystem change")

    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        write_provider(("halfway.txt", "changed on disk\n", "write-1")),
    )
    with make_client(root, database, factory=factory) as client:
        session_id = create_session(client, "halfway-session")
        point = checkpoint(client, session_id, "before half write")
        monkeypatch.setattr(BuiltinTools, "write_file", crash_after_write)
        started = client.post("/api/runs", json={
            "prompt": "write then crash", "session_id": session_id,
            "tools": ["write_file"], "permission": "workspace_write",
        })
        assert started.status_code == 200, started.text
        assert target.read_text(encoding="utf-8") == "changed on disk\n"

        plan = preview(client, session_id, point["id"]).json()
        assert plan["items"][0]["status"] == "unknown"
        assert plan["items"][0]["code"] == "unverified_write"
        assert plan["can_execute"] is False
        result = rollback(client, session_id, point["id"]).json()
        assert result["counts"] == {"reverted": 0, "failed": 0, "skipped": 1, "ready": 0}
        assert result["skipped"][0][1] == "unverified_write"
        assert target.read_text(encoding="utf-8") == "changed on disk\n"


def test_parent_and_subagent_writes_share_one_workspace_ledger(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "subagent.db"
    parent_provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            DELEGATE_TOOL, {"prompt": "create sub.txt", "tools": ["write_file"]},
            "delegate-1")], finish_reason="tool_calls"),
        ModelResponse(content="parent finished"),
        ModelResponse(content="parent finished with subagent"),
    ])
    subagent_factory = provider_factory(FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "write_file", {"file_path": "sub.txt", "content": "from child\n"},
            "child-write")], finish_reason="tool_calls"),
        ModelResponse(content="child finished"),
    ]))
    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        parent_provider,
    )

    with make_client(root, database, factory=factory,
                     subagent_factory=subagent_factory) as client:
        session_id = create_session(client, "subagent-session")
        point = checkpoint(client, session_id, "before delegation")
        started = client.post("/api/runs", json={
            "prompt": "delegate the write", "session_id": session_id,
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
            "permission": "workspace_write",
        })
        assert started.status_code == 200, started.text
        body = started.json()
        assert body["result"]["success"] is True, body
        assert (root / "sub.txt").read_text(encoding="utf-8") == "from child\n"
        rows = client.get(f"/api/sessions/{session_id}/subagents").json()["subagents"]
        assert len(rows) == 1 and rows[0]["status"] == "success"

        plan = preview(client, session_id, point["id"]).json()
        child_items = [item for item in plan["items"]
                       if item["file_path"] == "sub.txt"]
        assert len(child_items) == 1
        assert child_items[0]["status"] == "ready"
        assert child_items[0]["tool_name"] == "write_file"

        executed = rollback(client, session_id, point["id"]).json()
        assert executed["counts"]["reverted"] == 1
        assert not (root / "sub.txt").exists()

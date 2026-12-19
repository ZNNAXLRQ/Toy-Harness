"""SQLite checkpoints and reversible Web writes.

The suite exercises the real FastAPI app, the real SQLite store and the real
file tool.  It never opens a window or a foreground interactive process.
"""

import asyncio
import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import OpenAI

from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.state.persistence import records
from app.state.persistence.store import SqliteStore
from app.tools.builtin import BuiltinTools
from app.tools.file_write import FileWrite
from app.tools.rollback import RollbackManager
from app.tools.workspace import Workspace
from app.web import runtime as web_runtime
from app.web.api import create_app
from app.web.history import WebState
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


@pytest.mark.parametrize("change", ["new_write", "file_conflict"])
def test_stale_rollback_plan_does_not_touch_files_or_ledger(tmp_path, change):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "stale.db"
    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        write_provider(("first.txt", "first version", "first-write")),
        write_provider(("later.txt", "new file", "later-write")),
    )
    with make_client(root, database, factory=factory) as client:
        session_id = create_session(client, "stale-session")
        base = f"/api/sessions/{session_id}"
        point = checkpoint(client, session_id)
        endpoint = f"{base}/checkpoints/{point['id']}/rollback"

        def write(prompt):
            response = client.post("/api/runs", json={
                "prompt": prompt, "session_id": session_id,
                "tools": ["write_file"], "permission": "workspace_write",
            })
            assert response.status_code == 200 and response.json()["result"]["success"], response.text

        def ledger():
            with sqlite3.connect(database) as db:
                return tuple(db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                             for table in ("compensations", "rollback_actions"))

        write("first write")
        old = preview(client, session_id, point["id"]).json()
        assert old["counts"]["ready"] == 1
        if change == "new_write":
            write("write after preview")
        else:
            (root / "first.txt").write_text("external edit", encoding="utf-8")

        files_before = {path.name: path.read_bytes() for path in root.iterdir()}
        ledger_before = ledger()
        audit_before = client.get(f"{base}/audit").json()
        stale_body = {"plan_id": old["plan_id"]}
        for url, payload in [(endpoint, stale_body),
                             (f"{base}/rollback", {**stale_body, "checkpoint_id": point["id"]})]:
            rejected = client.post(url, json=payload)
            assert rejected.status_code == 409, rejected.text
            assert rejected.json() == {"error": "rollback_plan_changed"}
            assert {path.name: path.read_bytes() for path in root.iterdir()} == files_before
            assert ledger() == ledger_before
            assert client.get(f"{base}/audit").json() == audit_before

        fresh = preview(client, session_id, point["id"]).json()
        assert fresh["plan_id"] != old["plan_id"]
        if change == "new_write":
            assert [item["file_path"] for item in fresh["items"]] == ["later.txt", "first.txt"]
            executed = client.post(endpoint, json={"plan_id": fresh["plan_id"]})
            assert executed.status_code == 200, executed.text
            assert executed.json()["counts"]["reverted"] == 2
            assert not (root / "first.txt").exists() and not (root / "later.txt").exists()
        else:
            assert fresh["items"][0]["status"] == "conflict"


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
        assert plan["items"][0]["has_file_change"] is True
        compensation_id = plan["items"][0]["compensation_id"]
        change_url = f"/api/sessions/{session_id}/file-changes/{compensation_id}"
        diff = client.get(change_url)
        assert diff.status_code == 200
        assert diff.headers["cache-control"] == "no-store"
        assert secret not in diff.text and "receipt" not in diff.text
        expected_diff = diff.json()
        assert [(row["kind"], row["text"]) for row in expected_diff["rows"]] == [
            ("removed", "original"), ("added", "tool version [REDACTED]")]
        html = client.get(change_url, params={"view": "html"})
        assert html.status_code == 200
        assert 'class="removed"' in html.text and 'class="added"' in html.text
        assert secret not in html.text
        assert client.get(f"/api/sessions/other/file-changes/{compensation_id}").status_code == 404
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
        assert client.get(change_url).json() == expected_diff

        executed = rollback(client, session_id, point["id"])
        assert executed.status_code == 200, executed.text
        result = executed.json()
        assert result["ok"] is True
        assert result["counts"] == {"reverted": 1, "failed": 0, "skipped": 0, "ready": 0}
        assert result["results"][0]["action_id"]
        assert result["results"][0]["status"] == "reverted"
        assert result["results"][0]["has_file_change"] is True
        assert client.get(change_url).json() == expected_diff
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
        writes = [row for row in rows if row["kind"] == "write"]
        assert len({row["id"] for row in writes}) == 2
        assert all(row["before_exists"] is True for row in writes)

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


@pytest.mark.parametrize("legacy_first_write", [False, True])
def test_manual_checkpoint_excludes_prior_write_at_same_message_and_time(
        tmp_path, monkeypatch, legacy_first_write):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "notes.txt"
    target.write_text("base\n", encoding="utf-8")
    database = tmp_path / "checkpoint-order.db"
    monkeypatch.setattr(records.time, "time_ns", lambda: 1_800_000_000_000_000_000)

    # Avoid appending chat messages between the boundary and either write.
    state = WebState(database, root)
    session_id = state.create_session(title="checkpoint order").id
    manager = RollbackManager(state, root)
    writer = FileWrite(Workspace(root))

    def write(call_id, content):
        compensation_id = manager.prepare_write(
            session_id, run_id="run", call_id=call_id, tool_name="write_file",
            arguments={"file_path": "notes.txt", "content": content},
        )
        result = writer.write("notes.txt", content)
        assert result.status == "success"
        manager.record_result(compensation_id, result)
        row = state.load_compensation(compensation_id)
        assert row.status == "applied"
        return row

    first = write("write-a", "version A\n")
    point = manager.create_checkpoint(session_id)
    second = write("write-b", "version B\n")
    before, manual, after = (
        state.load_checkpoint(point_id)
        for point_id in (first.checkpoint_id, point["id"], second.checkpoint_id)
    )
    assert before.seq == manual.seq == after.seq == first.seq == second.seq == 0
    assert before.created_at == manual.created_at == after.created_at
    assert first.created_at == manual.created_at == second.created_at
    assert before.event_seq < manual.event_seq < after.event_seq
    assert target.read_text(encoding="utf-8") == "version B\n"

    if legacy_first_write:
        with sqlite3.connect(database) as db:
            db.execute("UPDATE checkpoints SET event_seq=NULL WHERE id=?", (before.id,))

    with make_client(root, database) as client:
        for point_id in (manual.id, after.id):
            response = preview(client, session_id, point_id)
            assert response.status_code == 200, response.text
            items = response.json()["items"]
            assert [(item["compensation_id"], item["status"]) for item in items] == [
                (second.id, "ready")]

        response = rollback(client, session_id, manual.id)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["ok"] is True
        assert [(item["compensation_id"], item["status"]) for item in result["results"]] == [
            (second.id, "reverted")]
        assert target.read_text(encoding="utf-8") == "version A\n"

        response = rollback(client, session_id, manual.id)
        assert response.status_code == 200, response.text
        again = response.json()
        assert again["ok"] is True
        assert again["counts"] == {"reverted": 0, "failed": 0, "skipped": 1, "ready": 0}
        assert [(item["compensation_id"], item["code"]) for item in again["results"]] == [
            (second.id, "already_reverted")]
        assert target.read_text(encoding="utf-8") == "version A\n"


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
        assert result["ok"] is False
        assert result["counts"] == {"reverted": 0, "failed": 1, "skipped": 0, "ready": 0}
        assert result["results"][0]["status"] == "unknown"
        assert result["results"][0]["code"] == "unverified_write"
        assert result["failed"] == [
            [result["results"][0]["call_id"], "unverified_write"]]
        assert result["skipped"] == []
        assert changed.read_text(encoding="utf-8") == "someone changed this\n"

        audits = client.get(f"/api/sessions/{changed_id}/audit").json()["audits"]
        changed_audits = [row for row in audits
                          if row["action"] == "rollback_performed"
                          and result["rollback_id"] in row["detail"]]
        assert len(changed_audits) == 1
        audit_detail = json.loads(changed_audits[0]["detail"])
        assert audit_detail["ok"] is False
        assert audit_detail["counts"]["failed"] == 1
        assert audit_detail["counts"]["skipped"] == 0
        assert audit_detail["results"][0]["status"] == "unknown"
        assert audit_detail["results"][0]["code"] == "unverified_write"

        untouched_plan = preview(client, untouched_id, untouched_point).json()
        assert untouched_plan["items"][0]["status"] == "not_applied"
        untouched_result = rollback(client, untouched_id, untouched_point).json()
        assert untouched_result["ok"] is True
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
        assert result["ok"] is False
        assert result["counts"] == {"reverted": 0, "failed": 1, "skipped": 0, "ready": 0}
        assert result["results"][0]["status"] == "unknown"
        assert result["failed"][0][1] == "unverified_write"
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


def test_registered_subworkspace_restart_rolls_back_its_own_scope(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    team = root / "team"
    team.mkdir()
    root_notes = root / "notes.txt"
    team_notes = team / "notes.txt"
    root_notes.write_text("root original\n", encoding="utf-8")
    team_notes.write_text("team original\n", encoding="utf-8")
    database = tmp_path / "subworkspace.db"

    async def register():
        store = SqliteStore(database, workspace=root)
        return await store.register_workspace(team, name="Team")

    team_id = asyncio.run(register()).id
    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        write_provider(("notes.txt", "team after\n", "write-1")),
    )
    with make_client(root, database, factory=factory) as client:
        started = client.post("/api/runs", json={
            "prompt": "prepare", "session_id": "team-session",
            "workspace_id": team_id, "tools": ["read_file"],
        })
        assert started.status_code == 200, started.text
        point = checkpoint(client, "team-session", "before team write")
        written = client.post("/api/runs", json={
            "prompt": "write team notes", "session_id": "team-session",
            "tools": ["write_file"], "permission": "workspace_write",
        })
        assert written.status_code == 200, written.text
        assert written.json()["result"]["success"] is True, written.text
        assert team_notes.read_text(encoding="utf-8") == "team after\n"
        assert root_notes.read_text(encoding="utf-8") == "root original\n"

        plan = preview(client, "team-session", point["id"]).json()
        assert plan["counts"]["ready"] == 1
        assert plan["items"][0]["file_path"] == "notes.txt"
        assert plan["items"][0]["action"] == "restore"

    with make_client(root, database) as client:
        body = preview(client, "team-session", point["id"])
        assert body.status_code == 200, body.text
        assert body.json()["counts"]["ready"] == 1
        assert body.json()["items"][0]["status"] == "ready"
        executed = rollback(client, "team-session", point["id"])
        assert executed.status_code == 200, executed.text
        result = executed.json()
        assert result["ok"] is True
        assert result["counts"]["reverted"] == 1
        assert team_notes.read_text(encoding="utf-8") == "team original\n"
        assert root_notes.read_text(encoding="utf-8") == "root original\n"

        repeated = rollback(client, "team-session", point["id"]).json()
        assert repeated["counts"]["skipped"] == 1
        assert repeated["skipped"][0][1] == "already_reverted"
        assert team_notes.read_text(encoding="utf-8") == "team original\n"
        assert root_notes.read_text(encoding="utf-8") == "root original\n"


def test_settlement_failure_after_rollback_is_recovered_without_replay(
        tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "notes.txt"
    target.write_text("before\n", encoding="utf-8")
    database = tmp_path / "settle.db"
    factory = provider_factory(
        FakeProvider([ModelResponse(content="ready")]),
        write_provider(("notes.txt", "after\n", "write-1")),
    )
    with make_client(root, database, factory=factory) as client:
        session_id = create_session(client, "settle-session")
        point = checkpoint(client, session_id, "before settle write")
        started = client.post("/api/runs", json={
            "prompt": "write notes", "session_id": session_id,
            "tools": ["write_file"], "permission": "workspace_write",
        })
        assert started.status_code == 200, started.text
        assert target.read_text(encoding="utf-8") == "after\n"

        original_finish = WebState.finish_write
        failures = []

        def fail_settlement(self, compensation_id, *, status, receipt=None,
                            detail=None):
            if status == "reverted" and not failures:
                failures.append(compensation_id)
                raise OSError("simulated state store failure after restore")
            return original_finish(self, compensation_id, status=status,
                                   receipt=receipt, detail=detail)

        monkeypatch.setattr(WebState, "finish_write", fail_settlement)
        first = rollback(client, session_id, point["id"])
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body["ok"] is False
        assert first_body["results"][0]["status"] == "unknown"
        assert first_body["results"][0]["code"] == "settlement_unconfirmed"
        assert target.read_text(encoding="utf-8") == "before\n"
        assert failures == [first_body["results"][0]["compensation_id"]]

        with sqlite3.connect(database) as db:
            status = db.execute(
                "SELECT status FROM compensations WHERE id=?",
                (first_body["results"][0]["compensation_id"],)).fetchone()[0]
        assert status == "applied"
        audits = client.get(f"/api/sessions/{session_id}/audit").json()["audits"]
        first_audit = next(row for row in audits
                           if row["action"] == "rollback_performed")
        assert first_body["results"][0]["action_id"] in first_audit["detail"]
        assert "settlement_unconfirmed" in first_audit["detail"]
        assert '"status": "reverted"' not in first_audit["detail"]

    monkeypatch.setattr(WebState, "finish_write", original_finish)
    file_rollbacks = []
    original_rollback = FileWrite.rollback

    def spy_rollback(self, receipt, *, retry=False):
        file_rollbacks.append(receipt)
        return original_rollback(self, receipt, retry=retry)

    monkeypatch.setattr(FileWrite, "rollback", spy_rollback)
    with make_client(root, database) as client:
        body = preview(client, session_id, point["id"])
        assert body.status_code == 200, body.text
        plan = body.json()
        assert plan["counts"]["ready"] == 0
        assert plan["counts"]["conflict"] == 0
        assert plan["items"][0]["status"] == "skipped"
        assert plan["items"][0]["code"] == "already_reverted"

        repeated = rollback(client, session_id, point["id"])
        assert repeated.status_code == 200, repeated.text
        again = repeated.json()
        assert again["ok"] is True
        assert again["counts"]["skipped"] == 1
        assert again["skipped"][0][1] == "already_reverted"
        assert file_rollbacks == []
        assert target.read_text(encoding="utf-8") == "before\n"

        first_action_id = first_body["results"][0]["action_id"]
        second_action_id = again["results"][0]["action_id"]
        with sqlite3.connect(database) as db:
            comp = db.execute(
                "SELECT status FROM compensations WHERE id=?",
                (first_body["results"][0]["compensation_id"],)).fetchone()[0]
            actions = dict(db.execute(
                "SELECT id,status FROM rollback_actions WHERE session_id=?",
                (session_id,)).fetchall())
        assert comp == "reverted"
        assert actions[first_action_id] == "reverted"
        assert actions[second_action_id] == "skipped"
        audits = client.get(f"/api/sessions/{session_id}/audit").json()["audits"]
        rollbacks = [row for row in audits
                     if row["action"] == "rollback_performed"]
        assert len(rollbacks) == 2
        assert first_action_id in rollbacks[0]["detail"]
        assert second_action_id in rollbacks[1]["detail"]


def test_restart_hides_config_credentials_from_checkpoints_and_rollback(
        tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    visible = root / "visible.txt"
    visible.write_text("visible original\n", encoding="utf-8")
    database = tmp_path / "redaction.db"
    secret = "tok_rollback_secret_7c41d9"
    credential_path = f"note-{secret}.txt"
    seen = []

    def complete(request):
        seen.append(json.loads(request.content))
        if len(seen) == 1:
            calls = [
                {"id": "call-visible", "type": "function", "function": {
                    "name": "write_file",
                    "arguments": json.dumps({
                        "file_path": "visible.txt", "content": "visible after\n"})}},
                {"id": f"call-{secret}", "type": "function", "function": {
                    "name": "write_file",
                    "arguments": json.dumps({
                        "file_path": credential_path, "content": "secret file\n"})}},
            ]
            message = {"role": "assistant", "content": None, "tool_calls": calls}
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": "done"}
            finish = "stop"
        return httpx.Response(200, json={
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": {"total_tokens": 3},
        })

    def configured(api_key):
        sdk = OpenAI(api_key=api_key, base_url="https://provider.invalid/v1",
                     http_client=httpx.Client(transport=httpx.MockTransport(complete)))
        sdk._harness_model = "mock-model"
        sdk._harness_api_key = api_key
        sdk._harness_base_url = "https://provider.invalid/v1"
        return sdk

    async def seed():
        store = SqliteStore(database, workspace=root)
        return await store.create_session(session_id="cred-session", title="cred")

    asyncio.run(seed())
    env_file = tmp_path / "provider.env"
    sdk = configured(secret)
    monkeypatch.setattr(web_runtime, "create_client", lambda *args, **kwargs: sdk)
    with TestClient(create_app(root, offline=False, database_path=database,
                               provider_env_file=env_file),
                    base_url=BASE_URL) as client:
        point = checkpoint(client, "cred-session", "before credential path write")
        started = client.post("/api/runs", json={
            "prompt": "write two files", "session_id": "cred-session",
            "tools": ["write_file"], "permission": "workspace_write",
        })
        assert started.status_code == 200, started.text
        assert started.json()["result"]["success"] is True, started.text
        assert visible.read_text(encoding="utf-8") == "visible after\n"
        assert (root / credential_path).read_text(encoding="utf-8") == "secret file\n"

        listed = client.get("/api/sessions/cred-session/checkpoints")
        assert listed.status_code == 200
        assert secret not in listed.text
        live_writes = {row["target"]: row for row in listed.json()["checkpoints"]
                       if row["kind"] == "write"}
        assert live_writes["visible.txt"]["call_id"] == "call-visible"
        sensitive_checkpoint = next(
            row for target, row in live_writes.items() if target != "visible.txt")
        sensitive_call_id = sensitive_checkpoint["call_id"]
        assert isinstance(sensitive_call_id, str) and sensitive_call_id
        assert secret not in sensitive_call_id

        live_preview = preview(client, "cred-session", point["id"])
        assert live_preview.status_code == 200
        assert secret not in live_preview.text
        live_by_path = {item["file_path"]: item
                        for item in live_preview.json()["items"]}
        assert live_by_path["visible.txt"]["call_id"] == "call-visible"
        live_sensitive = next(item for path, item in live_by_path.items()
                              if path != "visible.txt")
        assert live_sensitive["call_id"] == sensitive_call_id
        live_audits = client.get("/api/sessions/cred-session/audit")
        assert live_audits.status_code == 200
        assert secret not in live_audits.text

    rotated = configured("rotated-key-after-restart")
    monkeypatch.setattr(web_runtime, "create_client", lambda *args, **kwargs: rotated)
    with TestClient(create_app(root, offline=False, database_path=database,
                               provider_env_file=env_file),
                    base_url=BASE_URL) as client:
        listed = client.get("/api/sessions/cred-session/checkpoints")
        assert listed.status_code == 200, listed.text
        assert secret not in listed.text
        rows = listed.json()["checkpoints"]
        write_rows = [row for row in rows if row["kind"] == "write"]
        assert len(write_rows) == 2
        targets = {row["target"] for row in write_rows}
        assert "visible.txt" in targets
        restarted_writes = {row["target"]: row for row in write_rows}
        assert restarted_writes["visible.txt"]["call_id"] == "call-visible"
        assert sensitive_call_id in {row["call_id"] for row in write_rows}
        assert all(secret not in str(row.get("target") or "")
                   and secret not in str(row.get("description") or "")
                   and secret not in str(row.get("call_id") or "")
                   for row in write_rows)

        body = preview(client, "cred-session", point["id"])
        assert body.status_code == 200, body.text
        assert secret not in body.text
        plan = body.json()
        assert plan["counts"]["ready"] == 2
        by_path = {item["file_path"]: item for item in plan["items"]}
        assert "visible.txt" in by_path
        assert any("[REDACTED]" in path for path in by_path)
        assert all(secret not in str(path) for path in by_path)
        assert by_path["visible.txt"]["call_id"] == "call-visible"
        restarted_sensitive = next(item for path, item in by_path.items()
                                   if path != "visible.txt")
        assert restarted_sensitive["call_id"] == sensitive_call_id

        executed = rollback(client, "cred-session", point["id"])
        assert executed.status_code == 200, executed.text
        assert secret not in executed.text
        result = executed.json()
        assert result["ok"] is True
        assert result["counts"]["reverted"] == 2
        results_by_path = {item["file_path"]: item
                           for item in result["results"]}
        assert "visible.txt" in results_by_path
        assert results_by_path["visible.txt"]["call_id"] == "call-visible"
        restarted_sensitive_result = next(
            item for path, item in results_by_path.items()
            if path != "visible.txt")
        assert restarted_sensitive_result["call_id"] == sensitive_call_id
        assert "call-visible" in result["reverted"]
        assert sensitive_call_id in result["reverted"]
        assert visible.read_text(encoding="utf-8") == "visible original\n"
        assert not (root / credential_path).exists()

        repeated = rollback(client, "cred-session", point["id"])
        assert repeated.status_code == 200, repeated.text
        assert secret not in repeated.text
        again = repeated.json()
        assert again["ok"] is True
        assert again["counts"] == {"reverted": 0, "failed": 0,
                                   "skipped": 2, "ready": 0}
        assert {item[1] for item in again["skipped"]} == {"already_reverted"}
        assert {item["call_id"] for item in again["results"]} == {
            "call-visible", sensitive_call_id}
        assert visible.read_text(encoding="utf-8") == "visible original\n"
        assert not (root / credential_path).exists()

        audits = client.get("/api/sessions/cred-session/audit")
        assert audits.status_code == 200
        assert secret not in audits.text
        assert "visible.txt" in audits.text
        assert "call-visible" in audits.text
        assert sensitive_call_id in audits.text

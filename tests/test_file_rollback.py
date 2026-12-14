"""文件写入补偿：凭据、精确恢复/删除、冲突和失败清理。

测试只使用临时工作区，不启动任何窗口或前台交互进程。
"""

import base64
import hashlib
import json
import os
import shutil
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from app.common.api.llm_provider import ModelResponse, ModelToolCall
from app.common.api.state_store import ToolCallStatus
from app.state.persistence.store import SqliteStore
from app.tools.builtin import BuiltinTools
from app.tools.file_write import FileWrite, FileWriteResult, workspace_identifier
from app.tools.registry import create_builtin_registry
from app.tools.workspace import Workspace


class Approving:
    def __init__(self):
        self.requests = []

    def approve(self, request):
        self.requests.append(request)
        return True


@pytest.fixture
def root(tmp_path):
    return tmp_path


@pytest.fixture
def writer(root):
    return FileWrite(Workspace(root))


@pytest.fixture
def registry(root):
    return create_builtin_registry(root, Approving())


def receipt_parts(result):
    assert isinstance(result.receipt, str)
    return json.loads(result.receipt)


def temp_files(directory):
    return [path for path in directory.iterdir() if path.name.startswith(".harness-write-")]


def test_registry_write_keeps_legacy_result_and_hides_receipt(root, registry):
    result = registry.execute("call-1", "write_file", {"file_path": "notes.txt", "content": "第一版\n"})

    assert result.status == "success"
    assert result.data == {"file_path": "notes.txt", "characters_written": 4}
    assert isinstance(result, FileWriteResult)
    assert (root / "notes.txt").read_text(encoding="utf-8") == "第一版\n"

    saved = receipt_parts(result)
    assert saved["workspace"] == workspace_identifier(Workspace(root))
    assert saved["path"] == "notes.txt"
    assert saved["before"] is None
    assert set(saved) == {"workspace", "path", "before", "written"}
    assert set(saved["written"]) == {"hash", "mode", "modified_ns"}
    assert saved["written"]["hash"] == hashlib.sha256("第一版\n".encode("utf-8")).hexdigest()
    assert type(saved["written"]["mode"]) is int
    assert type(saved["written"]["modified_ns"]) is int

    public = result.to_dict()
    assert public["result"] == result.data
    assert "receipt" not in public
    assert "receipt" not in json.loads(result.to_content())
    assert "content" not in result.data


@pytest.mark.parametrize("modified_ns", [1_700_000_000_123_456_789, -1_000_000_000])
def test_overwrite_receipt_saves_before_bytes_and_rollback_restores_them(
        root, writer, modified_ns):
    target = root / "notes.txt"
    original = "原始\r\n".encode("utf-8")
    target.write_bytes(original)
    target.chmod(0o640)
    try:
        os.utime(target, ns=(modified_ns, modified_ns))
    except (OSError, OverflowError, ValueError) as error:
        pytest.skip(f"Filesystem does not support this timestamp: {error}")
    before = target.stat()
    if (before.st_mtime_ns < 0) != (modified_ns < 0):
        pytest.skip("Filesystem does not support negative timestamps")

    result = writer.write("notes.txt", "替换\n")
    assert result.status == "success"
    assert target.read_text(encoding="utf-8") == "替换\n"

    saved = receipt_parts(result)
    assert saved["before"] == {
        "content": base64.b64encode(original).decode("ascii"),
        "mode": stat.S_IMODE(before.st_mode),
        "modified_ns": before.st_mtime_ns,
    }
    if modified_ns < 0:
        assert saved["before"]["modified_ns"] < 0
    assert saved["written"]["hash"] == hashlib.sha256("替换\n".encode("utf-8")).hexdigest()

    preview = writer.preview_rollback(result.receipt)
    assert preview.status == "success"
    assert preview.data == {"file_path": "notes.txt", "action": "restore"}

    rolled_back = writer.rollback(result.receipt)
    assert rolled_back.status == "success"
    assert target.read_bytes() == original
    restored = target.stat()
    assert stat.S_IMODE(restored.st_mode) == stat.S_IMODE(before.st_mode)
    assert restored.st_mtime_ns == before.st_mtime_ns

    repeated = writer.rollback(result.receipt, retry=True)
    assert repeated.status == "success"
    assert repeated.data["already_restored"] is True


def test_rollback_new_file_removes_only_the_target(root, writer):
    (root / "folder").mkdir()
    sibling = root / "folder" / "keep.txt"
    sibling.write_text("keep", encoding="utf-8")

    result = writer.write("folder/created.txt", "new")
    assert result.status == "success"
    saved = receipt_parts(result)
    assert saved["before"] is None
    assert saved["path"] == "folder/created.txt"

    preview = writer.preview_rollback(result.receipt)
    assert preview.status == "success"
    assert preview.data == {"file_path": "folder/created.txt", "action": "remove"}

    assert writer.rollback(result.receipt).status == "success"
    assert not (root / "folder" / "created.txt").exists()
    assert sibling.read_text(encoding="utf-8") == "keep"
    assert (root / "folder").is_dir()

    repeated = writer.rollback(result.receipt, retry=True)
    assert repeated.status == "success"
    assert repeated.data["already_restored"] is True


@pytest.mark.parametrize("change", ["modify", "delete"])
def test_external_change_after_write_conflicts_and_is_not_overwritten(root, writer, change):
    target = root / "notes.txt"
    result = writer.write("notes.txt", "tool version")
    assert result.status == "success"

    if change == "modify":
        target.write_text("someone else", encoding="utf-8")
        expected = "someone else"
    else:
        target.unlink()
        expected = None

    preview = writer.preview_rollback(result.receipt)
    assert preview.status == "error"
    assert preview.data["code"] == "rollback_conflict"

    rolled_back = writer.rollback(result.receipt)
    assert rolled_back.status == "error"
    assert rolled_back.data["code"] == "rollback_conflict"
    if expected is None:
        assert not target.exists()
    else:
        assert target.read_text(encoding="utf-8") == expected


def test_receipt_is_bound_to_its_workspace_and_cannot_touch_another(root):
    first_root, second_root = root / "a", root / "b"
    first_root.mkdir()
    second_root.mkdir()
    first = FileWrite(Workspace(first_root))
    second = FileWrite(Workspace(second_root))
    (first_root / "note.txt").write_text("original", encoding="utf-8")

    written = first.write("note.txt", "written by a")
    assert written.status == "success"
    assert receipt_parts(written)["workspace"] == workspace_identifier(first.workspace)

    shutil.copy2(first_root / "note.txt", second_root / "note.txt")
    preview = second.preview_rollback(written.receipt)
    assert preview.status == "error"
    assert preview.data["code"] == "rollback_conflict"
    assert preview.data["file_path"] == "note.txt"

    rolled_back = second.rollback(written.receipt)
    assert rolled_back.status == "error"
    assert rolled_back.data["code"] == "rollback_conflict"
    assert (second_root / "note.txt").read_text(encoding="utf-8") == "written by a"

    restored = first.rollback(written.receipt)
    assert restored.status == "success"
    assert (first_root / "note.txt").read_text(encoding="utf-8") == "original"
    assert (second_root / "note.txt").read_text(encoding="utf-8") == "written by a"


def test_expected_version_guards_stale_and_create_only_writes(root, writer):
    created = writer.write("versioned.txt", "one", expected_version="missing")
    assert created.status == "success"
    assert isinstance(created.data["version"], str)

    updated = writer.write("versioned.txt", "two", expected_version=created.data["version"])
    assert updated.status == "success"
    assert updated.data["version"] != created.data["version"]
    assert (root / "versioned.txt").read_text(encoding="utf-8") == "two"

    stale = writer.write("versioned.txt", "three", expected_version=created.data["version"])
    assert stale.status == "error"
    assert stale.data["code"] == "version_conflict"
    assert (root / "versioned.txt").read_text(encoding="utf-8") == "two"

    create_only = writer.write("versioned.txt", "four", expected_version="missing")
    assert create_only.status == "error"
    assert create_only.data["code"] == "version_conflict"
    assert (root / "versioned.txt").read_text(encoding="utf-8") == "two"


def test_path_boundary_and_directory_targets_are_rejected(root, writer):
    outside = root.parent / f"{root.name}-outside.txt"
    outside.write_text("outside", encoding="utf-8")
    try:
        for value in ("../outside.txt", str(outside)):
            result = writer.write(value, "bad")
            assert result.status == "error"
            assert outside.read_text(encoding="utf-8") == "outside"

        folder = root / "folder"
        folder.mkdir()
        assert writer.write("folder", "bad").status == "error"
        assert folder.is_dir()
    finally:
        outside.unlink(missing_ok=True)


def test_symlink_targets_and_receipts_conflict_without_touching_outside(root, writer):
    outside = root.parent / f"{root.name}-outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = root / "link.txt"
    try:
        try:
            link.symlink_to(outside)
        except OSError as error:
            pytest.skip(f"Symlink creation unavailable: {error}")

        assert writer.write("link.txt", "bad").status == "error"
        assert outside.read_text(encoding="utf-8") == "outside"

        written = writer.write("notes.txt", "tool version")
        assert written.status == "success"
        (root / "notes.txt").unlink()
        (root / "notes.txt").symlink_to(outside)

        preview = writer.preview_rollback(written.receipt)
        rolled_back = writer.rollback(written.receipt)
        assert preview.status == "error"
        assert preview.data["code"] == "rollback_conflict"
        assert rolled_back.status == "error"
        assert rolled_back.data["code"] == "rollback_conflict"
        assert outside.read_text(encoding="utf-8") == "outside"
        assert (root / "notes.txt").is_symlink()
    finally:
        outside.unlink(missing_ok=True)


def test_link_like_targets_conflict_without_symlink_privilege(root, writer):
    target = root / "notes.txt"
    target.write_text("outside", encoding="utf-8")
    with patch("app.tools.workspace.linked",
               side_effect=lambda path: path.name == "notes.txt"):
        result = writer.write("notes.txt", "bad")
    assert result.status == "error"
    assert target.read_text(encoding="utf-8") == "outside"

    written = writer.write("rollback.txt", "tool")
    assert written.status == "success"
    with patch("app.tools.workspace.linked",
               side_effect=lambda path: path.name == "rollback.txt"):
        preview = writer.preview_rollback(written.receipt)
        rolled_back = writer.rollback(written.receipt)
    assert preview.status == "error"
    assert preview.data["code"] == "rollback_conflict"
    assert rolled_back.status == "error"
    assert rolled_back.data["code"] == "rollback_conflict"
    assert (root / "rollback.txt").read_text(encoding="utf-8") == "tool"


def test_forged_receipts_outside_workspace_are_conflicts(root, writer):
    outside = root.parent / f"{root.name}-outside.txt"
    outside.write_text("outside", encoding="utf-8")
    try:
        written = {"hash": hashlib.sha256(b"outside").hexdigest(),
                   "mode": stat.S_IMODE(outside.stat().st_mode),
                   "modified_ns": outside.stat().st_mtime_ns}
        workspace_key = workspace_identifier(writer.workspace)
        for value in ("../outside.txt", str(outside)):
            forged = json.dumps({"workspace": workspace_key, "path": value,
                                 "before": None, "written": written})
            result = writer.rollback(forged)
            assert result.status == "error"
            assert result.data["code"] == "rollback_conflict"
            assert outside.read_text(encoding="utf-8") == "outside"
    finally:
        outside.unlink(missing_ok=True)


@pytest.mark.parametrize("receipt", [
    "", None, "not json", "{}",
    json.dumps({"path": "x", "before": {}, "written": {}}),
    json.dumps({"workspace": "", "path": "x", "before": None, "written": {}}),
    json.dumps({"workspace": None, "path": "x", "before": None, "written": {}}),
    json.dumps({"workspace": "w", "path": "x", "before": None,
                "written": {"hash": "x", "mode": -1, "modified_ns": 0}}),
    json.dumps({"workspace": "w", "path": "x", "before": None,
                "written": {"hash": "x", "mode": 0o644, "modified_ns": "0"}}),
])
def test_malformed_receipts_are_rejected(writer, receipt):
    result = writer.rollback(receipt)
    assert result.status == "error"
    assert result.data["code"] == "invalid_receipt"


def test_failed_atomic_replace_keeps_target_and_removes_staging_files(root, writer):
    target = root / "notes.txt"
    target.write_bytes(b"original")

    with patch("app.tools.file_write.os.replace", side_effect=OSError("replace failed")):
        result = writer.write("notes.txt", "replacement")

    assert result.status == "error"
    assert "replace failed" in str(result.data)
    assert target.read_bytes() == b"original"
    assert temp_files(root) == []

    missing = root / "created.txt"
    with patch("app.tools.file_write.os.replace", side_effect=OSError("replace failed")):
        result = writer.write("created.txt", "new")
    assert result.status == "error"
    assert not missing.exists()
    assert temp_files(root) == []


def test_failed_rollback_keeps_the_written_file_and_removes_staging_files(root, writer):
    target = root / "notes.txt"
    target.write_bytes(b"original")
    written = writer.write("notes.txt", "tool version")
    assert written.status == "success"

    with patch("app.tools.file_write.os.replace", side_effect=OSError("replace failed")):
        rolled_back = writer.rollback(written.receipt)

    assert rolled_back.status == "error"
    assert rolled_back.data["code"] == "rollback_unavailable"
    assert target.read_bytes() == b"tool version"
    assert temp_files(root) == []


def test_target_lock_is_shared_between_writer_instances(root):
    barrier = threading.Barrier(2)

    def attempt(value):
        file_writer = FileWrite(Workspace(root))
        barrier.wait(timeout=10)
        return file_writer.write("race.txt", value, expected_version="missing")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["first", "second"]))

    successes = [result for result in results if result.status == "success"]
    conflicts = [result for result in results if result.status == "error"]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0].data["code"] == "version_conflict"
    assert (root / "race.txt").read_text(encoding="utf-8") in {"first", "second"}
    assert temp_files(root) == []


def test_prepare_reports_pre_write_version_for_checkpoint_wiring(root, writer):
    prepared = writer.prepare("notes.txt")
    assert prepared.status == "success"
    assert prepared.data == {
        "file_path": "notes.txt",
        "exists": False,
        "version": "missing",
        "mode": None,
        "modified_ns": None,
    }

    (root / "notes.txt").write_text("one", encoding="utf-8")
    prepared = writer.prepare("notes.txt")
    assert prepared.status == "success"
    assert prepared.data["exists"] is True
    assert isinstance(prepared.data["version"], str)
    assert prepared.data["version"] != "missing"
    assert type(prepared.data["mode"]) is int
    assert type(prepared.data["modified_ns"]) is int
    assert "content" not in prepared.data

    assert writer.prepare("../outside.txt").status == "error"
    assert writer.prepare(str(root.parent / "outside.txt")).status == "error"


async def test_sqlite_checkpoint_and_stored_receipt_drive_compensation(root):
    store = SqliteStore(root / "state.db", workspace=root)
    session_id = (await store.create_session(title="rollback")).id
    await store.start_turn(session_id, "update notes")
    await store.record_assistant_turn(
        session_id,
        ModelResponse(tool_calls=[ModelToolCall("call-1", "write_file", "{}")]),
    )
    checkpoint = await store.save_checkpoint(
        session_id,
        seq=await store.latest_message_seq(session_id),
        description="before writing notes",
    )
    assert checkpoint.session_id == session_id
    assert checkpoint.seq == await store.latest_message_seq(session_id)

    assert await store.claim_tool_call(
        "call-1",
        from_status=ToolCallStatus.PENDING,
        to_status=ToolCallStatus.DISPATCHED,
    )
    writer = FileWrite(Workspace(root))
    result = writer.write("notes.txt", "new")
    assert result.status == "success"
    await store.finish_tool_call("call-1", result)

    stored = await store.get_receipt("call-1")
    assert stored == result.receipt
    checkpoint_rows = await store.list_checkpoints(session_id)
    assert any(row.id == checkpoint.id for row in checkpoint_rows)

    rolled_back = FileWrite(Workspace(root)).rollback(stored)
    assert rolled_back.status == "success"
    assert not (root / "notes.txt").exists()


def test_rollback_target_normalizes_the_receipt_path(root, writer):
    result = writer.write("folder/notes.txt", "one")
    assert writer.rollback_target(result.receipt) == os.path.normcase("folder/notes.txt")
    with pytest.raises(ValueError):
        writer.rollback_target("{}")
    with pytest.raises(ValueError):
        writer.rollback_target(json.dumps({"path": "folder/notes.txt",
                                           "before": None, "written": {}}))
    with pytest.raises(ValueError):
        writer.rollback_target("not json")


def test_builtin_write_still_rejects_non_string_content(root):
    builtin = BuiltinTools(Workspace(root))
    result = builtin.write_file("notes.txt", 123)
    assert result.status == "error"
    assert not (root / "notes.txt").exists()

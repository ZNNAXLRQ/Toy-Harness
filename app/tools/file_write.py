import asyncio
import base64
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Mapping

from app.common.api.tool import ToolResult, ToolSpec
from app.common.security import redact
from app.tools.file_diff import build_file_diff
from app.tools.workspace import Workspace


@dataclass(frozen=True)
class FileWriteResult(ToolResult):
    change: dict[str, Any] | None = None


@dataclass(frozen=True)
class _FileVersion:
    data: bytes
    mode: int
    modified_ns: int

    def fingerprint(self) -> dict[str, str | int]:
        return {
            "hash": hashlib.sha256(self.data).hexdigest(),
            "mode": self.mode,
            "modified_ns": self.modified_ns,
        }

    @property
    def version(self) -> str:
        data = json.dumps(self.fingerprint(), sort_keys=True).encode("ascii")
        return hashlib.sha256(data).hexdigest()


def _snapshot(path: Path) -> _FileVersion | None:
    try:
        if not path.is_file():
            if path.exists():
                raise ValueError("Target must be a regular file")
            return None
        with path.open("rb") as file:
            data = file.read()
            info = os.fstat(file.fileno())
        return _FileVersion(data, stat.S_IMODE(info.st_mode), info.st_mtime_ns)
    except FileNotFoundError:
        return None


def _replace_file(path: Path, data: bytes, previous: _FileVersion | None, *, restore=False) -> _FileVersion:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            temporary.write(data)
            temporary.close()
            if previous is not None:
                staged.chmod(previous.mode & 0o777)
                if restore:
                    os.utime(staged, ns=(previous.modified_ns, previous.modified_ns))
            info = staged.stat()
            os.replace(staged, path)
            return _FileVersion(data, stat.S_IMODE(info.st_mode), info.st_mtime_ns)
        finally:
            temporary.close()
            if os.name == "nt" and staged.exists():
                staged.chmod(stat.S_IWRITE)
            staged.unlink(missing_ok=True)


def read_versioned_file(workspace: Workspace, file_path: str) -> ToolResult:
    try:
        path = workspace.resolve(file_path)
        with workspace.file_lock(path):
            snapshot = _snapshot(path)
        return ToolResult("success", {
            "file_path": path.relative_to(workspace.root).as_posix(),
            "content": snapshot.data.decode("utf-8") if snapshot else None,
            "version": snapshot.version if snapshot else "missing",
        })
    except (OSError, UnicodeError, TypeError, ValueError) as error:
        return ToolResult("error", redact(f"Error reading file version: {error}"))


class FileWrite:
    def __init__(self, workspace: Workspace, spec: ToolSpec):
        self.workspace = workspace
        self.spec = spec

    async def execute(self, arguments: Mapping[str, Any]) -> ToolResult:
        operation = self.replace if self.spec.name == "replace_text" else self.write
        return await asyncio.to_thread(operation, **arguments)

    def write(self, file_path: str, content: str, expected_version: str | None = None) -> ToolResult:
        return self._update(file_path, content, expected_version)

    def replace(self, file_path: str, old_text: str, new_text: str, expected_version: str) -> ToolResult:
        return self._update(file_path, new_text, expected_version, old_text=old_text)

    def _update(self, file_path: str, content: str, expected_version: str | None, *,
                old_text: str | None = None) -> ToolResult:
        try:
            data = content.encode("utf-8")
            path = self.workspace.resolve(file_path)
            relative = path.relative_to(self.workspace.root).as_posix()
            with self.workspace.file_lock(path):
                before = _snapshot(path)
                if expected_version is not None:
                    version = before.version if before else "missing"
                    if expected_version != version:
                        return ToolResult("error", {
                            "code": "version_conflict", "file_path": relative, "current_version": version,
                        })
                if before is not None and before.mode > 0o777:
                    raise ValueError("Cannot replace a file with special permission bits")
                if old_text is not None:
                    if not old_text:
                        raise ValueError("old_text must not be empty")
                    text = before.data.decode("utf-8") if before else ""
                    start = text.find(old_text)
                    if start < 0:
                        return ToolResult("error", {"code": "text_not_found", "file_path": relative})
                    if text.find(old_text, start + 1) >= 0:
                        return ToolResult("error", {"code": "ambiguous_match", "file_path": relative})
                    content = text[:start] + content + text[start + len(old_text):]
                    data = content.encode("utf-8")
                path.parent.mkdir(parents=True, exist_ok=True)
                written = _replace_file(path, data, before)
                saved = None if before is None else {
                    "content": base64.b64encode(before.data).decode("ascii"),
                    "mode": before.mode,
                    "modified_ns": before.modified_ns,
                }
                receipt = json.dumps({
                    "path": relative,
                    "before": saved,
                    "written": written.fingerprint(),
                })
            result = {"file_path": relative, "characters_written": len(content)}
            if expected_version is not None:
                result["version"] = written.version
            return FileWriteResult(
                "success", result, receipt,
                build_file_diff(before.data if before is not None else None, data),
            )
        except (OSError, UnicodeError, TypeError, ValueError) as error:
            return ToolResult("error", redact(f"Error writing file: {error}"))

    @staticmethod
    def rollback_target(receipt: str) -> str:
        return os.path.normcase(json.loads(receipt)["path"])

    async def rollback(self, receipt: str, *, retry: bool = False) -> ToolResult:
        return await asyncio.to_thread(self._restore, receipt, retry)

    async def preview_rollback(self, receipt: str) -> ToolResult:
        return await asyncio.to_thread(self._preview_restore, receipt)

    def _read_receipt(self, receipt: str) -> tuple[Path, _FileVersion | None, dict]:
        saved = json.loads(receipt)
        path = self.workspace.resolve(saved["path"])
        original = saved["before"]
        before = None if original is None else _FileVersion(
            base64.b64decode(original["content"], validate=True),
            original["mode"],
            original["modified_ns"],
        )
        if before is not None and (type(before.mode) is not int or not 0 <= before.mode <= 0o777
                                   or type(before.modified_ns) is not int):
            raise ValueError("Invalid saved file version")
        written = saved["written"]
        if (not isinstance(written, dict)
                or not isinstance(written.get("hash"), str)
                or type(written.get("mode")) is not int
                or type(written.get("modified_ns")) is not int):
            raise ValueError("Invalid written file version")
        return path, before, written

    def _preview_restore(self, receipt: str) -> ToolResult:
        try:
            path, before, written = self._read_receipt(receipt)
        except (KeyError, TypeError, ValueError):
            return ToolResult("error", {"code": "invalid_receipt"})
        except OSError:
            return ToolResult("error", {"code": "rollback_unavailable"})

        details = {
            "file_path": path.relative_to(self.workspace.root).as_posix(),
            "action": "remove" if before is None else "restore",
        }
        try:
            with self.workspace.file_lock(path):
                current = _snapshot(path)
        except ValueError:
            current = None
        except OSError:
            return ToolResult("error", {**details, "code": "rollback_unavailable"})
        if current is None or current.fingerprint() != written:
            return ToolResult("error", {**details, "code": "rollback_conflict"})
        return ToolResult("success", details)

    def _restore(self, receipt: str, retry: bool) -> ToolResult:
        try:
            path, before, written = self._read_receipt(receipt)
            with self.workspace.file_lock(path):
                current = _snapshot(path)
                if retry and current == before:
                    return ToolResult("success")
                if current is None or current.fingerprint() != written:
                    raise ValueError("File changed after the tool wrote it")
                if before is None:
                    path.unlink()
                else:
                    _replace_file(path, before.data, before, restore=True)
            return ToolResult("success")
        except (KeyError, TypeError, ValueError, OSError) as error:
            return ToolResult("error", redact(f"Error rolling back file: {error}"))

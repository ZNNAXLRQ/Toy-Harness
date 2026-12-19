"""可补偿的文件写入：原子替换、写前快照与回滚凭据。

边界说明：

- 只负责**本进程文件工具**写出的目标；进程被杀死时尚未落库的凭据无法恢复文件；
- 凭据包含写前字节（Base64）、权限位、修改时间、绑定工作区标识、工作区相对路径和写后指纹；
- 凭据只能由生成它的工作区使用；换到另一个工作区（即便同名且指纹相同）一律报冲突；
- 凭据只挂在 ``ToolResult.receipt`` 上，``to_dict()`` 不包含它，模型看不到原始字节；
- 回滚前必须重新读取目标并与写后指纹比较；外部改动、越界路径或符号链接一律报冲突，
  不覆盖、不删除别人的文件。

目标锁按 ``Workspace.resolve`` 之后的规范路径共享（同一进程内的父轮、子代理和多个
注册器共用一把锁）。Web 层已有的 ``WorkspaceClaims`` 仍负责更粗粒度的父子轮串行化；
本模块的锁保证版本比较、原子替换和回滚不会互相穿插。
"""

import base64
import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, RLock
from weakref import WeakValueDictionary

from app.common.model.runtime import ToolResult
from app.common.security import redact
from app.tools.file_diff import MAX_DIFF_BYTES
from app.tools.workspace import Workspace, linked


_TEMP_PREFIX = ".harness-write-"
_locks: WeakValueDictionary[str, RLock] = WeakValueDictionary()
_locks_guard = Lock()


class _InvalidReceipt(ValueError):
    """凭据格式不合法（不是我们写入时的结构）。"""


class _RollbackConflict(ValueError):
    """凭据合法，但目标已不可安全撤销（越界、链接或已被外部改动）。"""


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


@dataclass
class FileWriteResult(ToolResult):
    """写入结果；补偿凭据只给后端，``to_dict()`` 与 ``to_content()`` 都不会带出。"""

    receipt: str | None = None
    diff_source: tuple[bytes | None, bytes] | None = field(default=None, repr=False, compare=False)


def workspace_identifier(workspace: Workspace) -> str:
    """Canonical identity of a workspace root, comparable across instances.

    Windows paths are case-insensitive, so the root is normalized the same way
    as the target locks; receipts carry this value and refuse other workspaces.
    """

    return os.path.normcase(str(workspace.root))


def _file_lock(path: Path) -> RLock:
    """Return the process-wide target lock for a resolved path."""

    key = os.path.normcase(str(path))
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = RLock()
            _locks[key] = lock
        return lock


def _snapshot(path: Path) -> _FileVersion | None:
    """Read the current regular file, rejecting links, directories and devices."""

    if path.exists() or path.is_symlink():
        if linked(path):
            raise ValueError("Links and reparse points are not allowed in workspace paths")
    if not path.is_file():
        if path.exists() or path.is_symlink():
            raise ValueError("Target must be a regular file")
        return None
    with path.open("rb") as file:
        data = file.read()
        info = os.fstat(file.fileno())
    return _FileVersion(data, stat.S_IMODE(info.st_mode), info.st_mtime_ns)


def _replace_file(path: Path, data: bytes, previous: _FileVersion | None, *,
                  restore: bool = False) -> _FileVersion:
    """Stage bytes beside the target and atomically replace it.

    The staging file is always removed, including when writing, chmod, utime or
    ``os.replace`` fails.  That keeps a failed write free of temporary debris.
    """

    with NamedTemporaryFile(dir=path.parent, prefix=_TEMP_PREFIX, suffix=".tmp",
                            delete=False) as temporary:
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
            try:
                if os.name == "nt" and staged.exists():
                    staged.chmod(stat.S_IWRITE)
                staged.unlink(missing_ok=True)
            except OSError:
                # Never mask the original write error with a cleanup failure.
                pass


def _saved_version(version: _FileVersion | None) -> dict[str, str | int] | None:
    if version is None:
        return None
    return {
        "content": base64.b64encode(version.data).decode("ascii"),
        "mode": version.mode,
        "modified_ns": version.modified_ns,
    }


def _decode_saved_version(value) -> _FileVersion | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"content", "mode", "modified_ns"}:
        raise _InvalidReceipt("Invalid saved file version")
    content, mode, modified_ns = value["content"], value["mode"], value["modified_ns"]
    if not isinstance(content, str) or type(mode) is not int or not 0 <= mode <= 0o777 \
            or type(modified_ns) is not int:
        raise _InvalidReceipt("Invalid saved file version")
    try:
        data = base64.b64decode(content, validate=True)
    except (TypeError, ValueError) as error:
        raise _InvalidReceipt("Invalid saved file content") from error
    return _FileVersion(data, mode, modified_ns)


def _decode_written_version(value) -> dict[str, str | int]:
    if not isinstance(value, dict) or set(value) != {"hash", "mode", "modified_ns"}:
        raise _InvalidReceipt("Invalid written file version")
    digest, mode, modified_ns = value["hash"], value["mode"], value["modified_ns"]
    if not isinstance(digest, str) or type(mode) is not int or not 0 <= mode <= 0o777 \
            or type(modified_ns) is not int:
        raise _InvalidReceipt("Invalid written file version")
    return {"hash": digest, "mode": mode, "modified_ns": modified_ns}


def _same_version(current: _FileVersion | None, expected: _FileVersion | None) -> bool:
    if expected is None:
        return current is None
    return current is not None and (current.data, current.mode, current.modified_ns) == \
        (expected.data, expected.mode, expected.modified_ns)


class FileWrite:
    """Synchronous writer with backend-only receipts and compensating rollback."""

    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def prepare(self, file_path: str) -> ToolResult:
        """Capture pre-write path/version for checkpoint or credential wiring.

        This is a backend helper, not a registered model tool: it returns metadata
        only, never the file bytes or a receipt.
        """

        try:
            path = self.workspace.resolve(file_path)
            relative = path.relative_to(self.workspace.root).as_posix()
            with _file_lock(path):
                before = _snapshot(path)
            return ToolResult("success", {
                "file_path": relative,
                "exists": before is not None,
                "version": before.version if before is not None else "missing",
                "mode": before.mode if before is not None else None,
                "modified_ns": before.modified_ns if before is not None else None,
            })
        except (OSError, UnicodeError, TypeError, ValueError) as error:
            return ToolResult("error", redact(f"Error preparing file write: {error}"))

    def write(self, file_path: str, content: str,
              expected_version: str | None = None) -> ToolResult:
        """Create or replace a UTF-8 file and return a backend-only receipt."""

        try:
            if not isinstance(content, str):
                raise TypeError("content must be a string")
            if expected_version is not None and not isinstance(expected_version, str):
                raise TypeError("expected_version must be a string or null")
            data = content.encode("utf-8")
            path = self.workspace.resolve(file_path)
            relative = path.relative_to(self.workspace.root).as_posix()
            with _file_lock(path):
                before = _snapshot(path)
                if expected_version is not None:
                    current_version = before.version if before is not None else "missing"
                    if expected_version != current_version:
                        return ToolResult("error", {
                            "code": "version_conflict",
                            "file_path": relative,
                            "current_version": current_version,
                        })
                if before is not None and before.mode > 0o777:
                    raise ValueError("Cannot replace a file with special permission bits")
                path.parent.mkdir(parents=True, exist_ok=True)
                written = _replace_file(path, data, before)
                receipt = json.dumps({
                    "workspace": workspace_identifier(self.workspace),
                    "path": relative,
                    "before": _saved_version(before),
                    "written": written.fingerprint(),
                }, ensure_ascii=False, separators=(",", ":"))
            result = {"file_path": relative, "characters_written": len(content)}
            if expected_version is not None:
                result["version"] = written.version
            original = before.data if before is not None else None
            diff_source = (original, data) if max(len(original or b""), len(data)) <= MAX_DIFF_BYTES else None
            return FileWriteResult("success", result, receipt=receipt, diff_source=diff_source)
        except (OSError, UnicodeError, TypeError, ValueError) as error:
            return ToolResult("error", redact(f"Error writing file: {error}"))

    @staticmethod
    def rollback_target(receipt: str) -> str:
        """Normalized target key used to order/skip conflicting compensations."""

        if not isinstance(receipt, str) or not receipt:
            raise _InvalidReceipt("Invalid rollback receipt")
        try:
            saved = json.loads(receipt)
        except (TypeError, ValueError) as error:
            raise _InvalidReceipt("Invalid rollback receipt") from error
        if not isinstance(saved, dict) \
                or set(saved) != {"workspace", "path", "before", "written"}:
            raise _InvalidReceipt("Invalid rollback receipt")
        if not isinstance(saved["workspace"], str) or not saved["workspace"] \
                or not isinstance(saved["path"], str) or not saved["path"]:
            raise _InvalidReceipt("Invalid rollback receipt")
        return os.path.normcase(saved["path"])

    def preview_rollback(self, receipt: str) -> ToolResult:
        """Check whether the current target still matches the post-write fingerprint."""

        details = None
        try:
            path, before, written = self._read_receipt(receipt)
            details = self._details(path, before)
            with _file_lock(path):
                current = _snapshot(path)
        except _InvalidReceipt:
            return ToolResult("error", {"code": "invalid_receipt"})
        except _RollbackConflict as error:
            return ToolResult("error", {**self._fallback_details(receipt),
                                        "code": "rollback_conflict", "reason": str(error)})
        except OSError as error:
            return ToolResult("error", {**self._fallback_details(receipt),
                                        "code": "rollback_unavailable", "reason": redact(error)})
        except (TypeError, ValueError) as error:
            return ToolResult("error", {**(details or self._fallback_details(receipt)),
                                        "code": "rollback_conflict", "reason": redact(error)})
        if current is None or current.fingerprint() != written:
            return ToolResult("error", {**details, "code": "rollback_conflict"})
        return ToolResult("success", details)

    def rollback(self, receipt: str, *, retry: bool = False) -> ToolResult:
        """Undo one successful write when the current file still matches its receipt.

        ``retry=True`` treats an already-restored target as success so a caller can
        safely repeat an interrupted compensation.
        """

        details = None
        try:
            path, before, written = self._read_receipt(receipt)
            details = self._details(path, before)
            with _file_lock(path):
                current = _snapshot(path)
                if retry and _same_version(current, before):
                    return ToolResult("success", {**details, "already_restored": True})
                if current is None or current.fingerprint() != written:
                    return ToolResult("error", {**details, "code": "rollback_conflict"})
                if before is None:
                    path.unlink()
                else:
                    _replace_file(path, before.data, before, restore=True)
            return ToolResult("success", details)
        except _InvalidReceipt:
            return ToolResult("error", {"code": "invalid_receipt"})
        except _RollbackConflict as error:
            return ToolResult("error", {**self._fallback_details(receipt),
                                        "code": "rollback_conflict", "reason": str(error)})
        except OSError as error:
            return ToolResult("error", {**(details or self._fallback_details(receipt)),
                                        "code": "rollback_unavailable", "reason": redact(error)})
        except (TypeError, ValueError) as error:
            return ToolResult("error", {**(details or self._fallback_details(receipt)),
                                        "code": "rollback_conflict", "reason": redact(error)})

    def _read_receipt(self, receipt: str) -> tuple[Path, _FileVersion | None, dict[str, str | int]]:
        if not isinstance(receipt, str) or not receipt:
            raise _InvalidReceipt("Invalid rollback receipt")
        try:
            saved = json.loads(receipt)
        except (TypeError, ValueError) as error:
            raise _InvalidReceipt("Invalid rollback receipt") from error
        if not isinstance(saved, dict) \
                or set(saved) != {"workspace", "path", "before", "written"}:
            raise _InvalidReceipt("Invalid rollback receipt")
        value = saved["path"]
        if not isinstance(value, str) or not value:
            raise _InvalidReceipt("Invalid rollback path")
        before = _decode_saved_version(saved["before"])
        written = _decode_written_version(saved["written"])
        bound = saved["workspace"]
        if not isinstance(bound, str) or not bound:
            raise _InvalidReceipt("Invalid rollback workspace")
        if bound != workspace_identifier(self.workspace):
            raise _RollbackConflict("Receipt belongs to a different workspace")
        try:
            path = self.workspace.resolve(value)
        except (OSError, TypeError, ValueError) as error:
            raise _RollbackConflict(str(error)) from error
        return path, before, written

    def _details(self, path: Path, before: _FileVersion | None) -> dict[str, str]:
        return {
            "file_path": path.relative_to(self.workspace.root).as_posix(),
            "action": "remove" if before is None else "restore",
        }

    @staticmethod
    def _fallback_details(receipt) -> dict[str, str]:
        """Best-effort file path for error reporting, never a workspace lookup."""

        try:
            value = json.loads(receipt)["path"]
            if isinstance(value, str) and value:
                return {"file_path": value}
        except (KeyError, TypeError, ValueError):
            pass
        return {}


__all__ = ["FileWrite", "FileWriteResult", "workspace_identifier"]

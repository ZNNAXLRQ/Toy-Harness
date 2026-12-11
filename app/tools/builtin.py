# 来源：D:/Programs/Python/OOAD/Assignment1/agent.py:read_file/write_file/list_files/_run_process/execute_command/run_python（50–127 行）。
# 功能：保留 UTF-8 文件读写、递归空目录、argv 执行、真实输出及超时；新增显式工作区和统一结果。
# 后续：大文件/输出限额、写前备份和补偿、进程树终止及沙箱；审批由 Registry 统一执行。
import os
import subprocess
import sys

from app.common.model.runtime import ToolResult
from app.common.api.tool import ToolSpec
from app.tools.file_write import FileWrite, read_versioned_file
from app.tools.schemas import TOOL_SCHEMAS
from app.tools.workspace import Workspace


_WRITE_SPEC = ToolSpec(**next(item["function"] for item in TOOL_SCHEMAS if item["function"]["name"] == "write_file"))
_SEARCH_MAX_ENTRIES = 2_000
_SEARCH_MAX_FILE_BYTES = 1_048_576
_READ_LINES_MAX = 100
_READ_LINE_MAX_CHARS = 4_000
_READ_LINES_MAX_CHARS = 32_000


class BuiltinTools:
    def __init__(self, workspace: Workspace, timeout=15.0):
        if not 0 < timeout < float("inf"):
            raise ValueError("Process timeout must be positive and finite")
        self.workspace, self.timeout = workspace, timeout
        self._file_writer = FileWrite(workspace, _WRITE_SPEC)

    def read_file(self, file_path: str):
        """Read a UTF-8 text file inside the workspace."""
        try:
            path = self.workspace.resolve(file_path)
            with self.workspace.file_lock(path):
                return ToolResult("success", path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, TypeError, ValueError) as error:
            return ToolResult("error", f"Error reading file: {error}")

    def read_file_lines(self, file_path: str, start_line: int = 1, max_lines: int = 50):
        """Read a bounded, one-based range of lines from a UTF-8 workspace file."""
        if isinstance(start_line, bool) or not isinstance(start_line, int) or start_line < 1:
            return ToolResult("error", "start_line must be a positive integer")
        if isinstance(max_lines, bool) or not isinstance(max_lines, int) or not 1 <= max_lines <= _READ_LINES_MAX:
            return ToolResult("error", f"max_lines must be between 1 and {_READ_LINES_MAX}")
        try:
            path = self.workspace.resolve(file_path)
            output, remaining, has_more = [], _READ_LINES_MAX_CHARS, False
            number = 0
            chunk_size = _READ_LINE_MAX_CHARS + 1
            with self.workspace.file_lock(path), path.open("r", encoding="utf-8") as file:
                while prefix := file.readline(chunk_size):
                    number += 1
                    if number >= start_line and (len(output) >= max_lines or remaining == 0):
                        has_more = True
                        break
                    if number >= start_line:
                        line = prefix.removesuffix("\n")
                        text = line[:min(_READ_LINE_MAX_CHARS, remaining)]
                        output.append({"line": number, "text": text, "clipped": len(text) < len(line)})
                        remaining -= len(text)
                    if len(prefix) == chunk_size and not prefix.endswith("\n"):
                        while rest := file.readline(chunk_size):
                            if rest.endswith("\n"):
                                break
            return ToolResult("success", {
                "file_path": path.relative_to(self.workspace.root).as_posix(),
                "lines": output, "has_more": has_more,
            })
        except (OSError, UnicodeError, TypeError, ValueError) as error:
            return ToolResult("error", f"Error reading file lines: {error}")

    def write_file(self, file_path: str, content: str, expected_version: str | None = None):
        """Create or replace a UTF-8 text file, creating parent directories if needed."""
        if expected_version is not None:
            result = self._file_writer.write(file_path, content, expected_version)
            return ToolResult(result.status, result.data)
        if not isinstance(content, str):
            return ToolResult("error", "Error writing file: content must be a string")
        try:
            path = self.workspace.resolve(file_path)
            with self.workspace.file_lock(path):
                path.parent.mkdir(parents=True, exist_ok=True)
                written = path.write_text(content, encoding="utf-8")
            return ToolResult("success", {"file_path": path.relative_to(self.workspace.root).as_posix(),
                                          "characters_written": written})
        except (OSError, UnicodeError, TypeError, ValueError) as error:
            return ToolResult("error", f"Error writing file: {error}")

    def list_files(self, directory: str):
        """Recursively list relative paths, including empty directories; reject links."""
        try:
            root = self.workspace.resolve(directory)
            files, directories, pending = [], [], [root]
            while pending:
                for entry in pending.pop().iterdir():
                    path = self.workspace.resolve(str(entry))
                    relative = path.relative_to(root).as_posix()
                    if path.is_dir():
                        directories.append(relative)
                        pending.append(path)
                    elif path.is_file():
                        files.append(relative)
            return ToolResult("success", {"files": sorted(files), "directories": sorted(directories)})
        except (OSError, UnicodeError, TypeError, ValueError) as error:
            return ToolResult("error", f"Error listing directory: {error}")

    def read_file_version(self, file_path: str):
        result = read_versioned_file(self.workspace, file_path)
        return ToolResult(result.status, result.data)

    def replace_text(self, file_path: str, old_text: str, new_text: str, expected_version: str):
        result = self._file_writer.replace(file_path, old_text, new_text, expected_version)
        return ToolResult(result.status, result.data)

    def search_text(self, query: str, directory: str = ".", max_results: int = 50):
        if not query or "\r" in query or "\n" in query:
            return ToolResult("error", "query must be non-empty and on one line")
        if not 1 <= max_results <= 100:
            return ToolResult("error", "max_results must be between 1 and 100")

        matches = []
        checked = 0
        try:
            pending = [self.workspace.resolve(directory)]
            while pending:
                for entry in sorted(pending.pop().iterdir()):
                    if checked == _SEARCH_MAX_ENTRIES:
                        return ToolResult("success", {"matches": matches, "truncated": True})
                    checked += 1
                    try:
                        path = self.workspace.resolve(str(entry))
                        if path.is_dir():
                            pending.append(path)
                            continue
                        if not path.is_file():
                            continue
                        with self.workspace.file_lock(path), path.open("rb") as file:
                            data = file.read(_SEARCH_MAX_FILE_BYTES + 1)
                        if len(data) > _SEARCH_MAX_FILE_BYTES or b"\x00" in data:
                            continue
                        text = data.decode("utf-8")
                    except (OSError, UnicodeError, ValueError):
                        continue
                    relative = path.relative_to(self.workspace.root).as_posix()
                    for number, line in enumerate(text.splitlines(), start=1):
                        column = line.find(query)
                        if column >= 0:
                            if len(matches) == max_results:
                                return ToolResult("success", {"matches": matches, "truncated": True})
                            start = max(0, column - 40)
                            matches.append({
                                "file_path": relative, "line": number, "column": column + 1,
                                "text": line[start:start + 240],
                            })
            return ToolResult("success", {"matches": matches, "truncated": False})
        except (OSError, TypeError, ValueError) as error:
            return ToolResult("error", f"Error searching workspace: {error}")

    def _run_process(self, command: list[str]):
        try:
            environment = {name: value for name, value in os.environ.items()
                           if name.upper() not in {"BASE_URL", "PYTHONPATH", "PYTHONHOME"}
                           and not any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD"))}
            environment.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
            result = subprocess.run(
                command, cwd=self.workspace.root, shell=False, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=self.timeout,
                stdin=subprocess.DEVNULL, env=environment,
            )
            return ToolResult("success" if result.returncode == 0 else "error",
                              {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr})
        except subprocess.TimeoutExpired as error:
            stdout, stderr = error.stdout or "", error.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            return ToolResult("error", {"returncode": None, "stdout": stdout, "stderr": stderr,
                                        "error": f"Process timed out after {error.timeout} seconds."})
        except (OSError, ValueError) as error:
            return ToolResult("error", {"returncode": None, "stdout": "", "stderr": str(error)})

    def execute_command(self, command: list[str]):
        """Execute an argv list; the registry must approve this sensitive operation first."""
        if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
            return ToolResult("error", {"returncode": None, "stdout": "",
                                        "stderr": "command must be a non-empty list of strings"})
        return self._run_process(command)

    def run_python(self, file_path: str, args: list[str] | None = None):
        """Run a workspace Python file using the current interpreter and optional argv."""
        if args is not None and (not isinstance(args, list) or not all(isinstance(arg, str) for arg in args)):
            return ToolResult("error", {"returncode": None, "stdout": "", "stderr": "args must be a list of strings or null"})
        try:
            path = self.workspace.resolve(file_path)
            return self._run_process([sys.executable, str(path), *(args or [])])
        except (OSError, TypeError, ValueError) as error:
            return ToolResult("error", {"returncode": None, "stdout": "", "stderr": str(error)})

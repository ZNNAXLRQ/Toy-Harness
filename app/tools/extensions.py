"""Local extension contract and bounded process execution.

An extension is a JSON-Schema function definition plus a Python callable from
the current process.  Registration reuses ``registry.validate_tool_interfaces``
so the schema and callable signature cannot drift apart, and duplicate names are
rejected because approval records refer to tool names rather than closures.

New capabilities are unavailable by default: registering an extension only
stores its definition; it is exposed and executable only when its name is in the
registry's explicit allow scope (or ``enabled=True`` is passed for that one
registration).  Approval injection and tool-directory assembly stay in the
wiring layer.

No plugin discovery, dynamic import, or subprocess-based tool loading happens
here.  ``ControlledProcess`` reuses ``BuiltinTools`` argument/workspace handling
and replaces only the process launch with an allow-list, a timeout and bounded
stdout/stderr capture.
"""

from copy import deepcopy
from dataclasses import dataclass
import inspect
import os
from pathlib import Path
import re
import subprocess
from threading import Lock, Thread
from typing import Any, Callable, Mapping

from app.common.exception import ToolError
from app.common.model.runtime import ToolResult
from app.tools.builtin import BuiltinTools
from app.tools.schemas import TOOL_SCHEMAS

EXTENSION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
MAX_OUTPUT_BYTES_CAP = 1024 * 1024


def _process_schema():
    for item in TOOL_SCHEMAS:
        if item.get("function", {}).get("name") == "execute_command":
            return deepcopy(item)
    raise RuntimeError("execute_command schema is missing")


PROCESS_SCHEMA = _process_schema()


class ExtensionError(ToolError, ValueError):
    """A malformed, duplicate or unknown extension registration."""

    code = "extension_error"


class ExtensionUnavailable(ExtensionError):
    """A registered extension that is outside the explicit allow scope."""

    code = "extension_unavailable"


def _extension_name(schema):
    if not isinstance(schema, Mapping):
        raise ExtensionError("Extension schema must be an object")
    spec = schema.get("function")
    if not isinstance(spec, Mapping):
        raise ExtensionError("Extension schema must contain a function object")
    name = spec.get("name")
    if not isinstance(name, str) or not EXTENSION_NAME_RE.fullmatch(name):
        raise ExtensionError(f"Invalid extension name: {name!r}")
    return name


@dataclass(frozen=True)
class LocalExtension:
    """One in-process tool definition and its callable."""

    schema: Mapping[str, Any]
    function: Callable[..., Any]
    sensitive: bool = False

    @property
    def name(self):
        return _extension_name(self.schema)


def extension_from(tool, *, schema=None, sensitive=False):
    """Build an extension from a local tool object exposing ``schema`` and a method."""

    source = schema if schema is not None else getattr(tool, "schema", None)
    if not isinstance(source, Mapping):
        raise TypeError("tool must expose a schema mapping")
    copied = deepcopy(dict(source))
    name = _extension_name(copied)
    function = getattr(tool, name, None)
    if not callable(function):
        raise TypeError(f"tool must expose a callable named {name!r}")
    return LocalExtension(schema=copied, function=function, sensitive=sensitive)


class LocalExtensionRegistry:
    """Register local extensions and expose only the explicitly allowed ones."""

    def __init__(self, allowed=()):
        if isinstance(allowed, str):
            raise TypeError("allowed must be an iterable of extension names")
        try:
            names = tuple(allowed)
        except TypeError as error:
            raise TypeError("allowed must be an iterable of extension names") from error
        self._allowed = frozenset(self._name(value) for value in names)
        self._extensions = {}
        self._order = []
        self._enabled = set()

    @staticmethod
    def _name(value):
        if not isinstance(value, str) or not EXTENSION_NAME_RE.fullmatch(value):
            raise ExtensionError(f"Invalid extension name: {value!r}")
        return value

    def register(self, extension, *, enabled=None):
        """Register one extension; duplicate names and schema drift are errors."""

        if not isinstance(extension, LocalExtension):
            raise TypeError("extension must be a LocalExtension")
        if not isinstance(extension.sensitive, bool):
            raise TypeError("extension sensitive flag must be a boolean")
        if enabled is not None and not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean or null")
        # Imported lazily so the wiring layer may import this module while it
        # constructs the builtin registry without creating a circular import.
        from app.tools.registry import validate_tool_interfaces

        schema = deepcopy(dict(extension.schema))
        name = self._name(_extension_name(schema))
        try:
            errors = validate_tool_interfaces([schema], {name: extension.function})
        except (TypeError, ValueError) as error:
            raise ExtensionError(f"Invalid extension {name}: {error}") from error
        if errors:
            raise ExtensionError(f"Invalid extension {name}: " + "; ".join(errors))
        if name in self._extensions:
            raise ExtensionError(f"Extension already registered: {name}")
        self._extensions[name] = LocalExtension(schema, extension.function, extension.sensitive)
        self._order.append(name)
        if enabled is True or (enabled is None and name in self._allowed):
            self._enabled.add(name)
        return self._extensions[name]

    @property
    def schemas(self):
        return [
            deepcopy(self._extensions[name].schema)
            for name in self._order
            if name in self._enabled
        ]

    @property
    def functions(self):
        return {
            name: self._extensions[name].function
            for name in self._order
            if name in self._enabled
        }

    @property
    def sensitive(self):
        return frozenset(
            name for name in self._order
            if name in self._enabled and self._extensions[name].sensitive
        )

    @property
    def names(self):
        return tuple(self._order)

    @property
    def enabled_names(self):
        return tuple(name for name in self._order if name in self._enabled)

    def is_enabled(self, name):
        return isinstance(name, str) and name in self._enabled

    def get(self, name):
        if not isinstance(name, str):
            raise ExtensionError("Extension name must be a string")
        if name not in self._extensions:
            raise ExtensionError(f"Unknown extension: {name}")
        if name not in self._enabled:
            raise ExtensionUnavailable(f"Extension is not enabled: {name}")
        return self._extensions[name]

    def execute(self, call_id, name, arguments):
        """Validate argument types and run an enabled extension; never raise."""

        try:
            from app.tools.registry import validate_arguments

            extension = self.get(name)
            if not isinstance(arguments, Mapping):
                raise TypeError("arguments must be an object")
            values = dict(arguments)
            parameters = extension.schema["function"].get("parameters", {})
            validate_arguments(values, parameters)
            inspect.signature(extension.function).bind(**values)
            result = extension.function(**values)
            return result if isinstance(result, ToolResult) else ToolResult("success", result)
        except Exception as error:
            return ToolResult("error", f"Extension error ({type(error).__name__}): {error}")

    def export(self):
        """Return a copy usable by the wiring layer to assemble the tool directory."""

        return {
            "schemas": self.schemas,
            "functions": self.functions,
            "sensitive": self.sensitive,
        }


def _canonical_path(value, root):
    """Resolve one configured or requested executable to a canonical absolute path.

    Relative entries keep the workspace-relative configuration semantics: they
    are anchored at the workspace root rather than looked up on the system PATH.
    """

    path = Path(value)
    if not path.is_absolute():
        path = Path(root) / path
    return os.path.realpath(os.path.abspath(os.fspath(path)))


def _command_key(value, root):
    return os.path.normcase(_canonical_path(value, root))


def _is_executable(program):
    if os.name == "nt":
        from ctypes import WinDLL, byref, wintypes

        # Inspect the image without starting it. Legacy DOS/OS2 images and
        # batch files are not native Windows executables for this launcher.
        get_binary_type = WinDLL("kernel32").GetBinaryTypeW
        get_binary_type.argtypes = (wintypes.LPCWSTR, wintypes.LPDWORD)
        get_binary_type.restype = wintypes.BOOL
        binary_type = wintypes.DWORD()
        return bool(get_binary_type(program, byref(binary_type))) and binary_type.value in (
            0, 6,  # SCS_32BIT_BINARY, SCS_64BIT_BINARY
        )
    return os.access(program, os.X_OK)


def _process_environment():
    environment = {
        name: value for name, value in os.environ.items()
        if name.upper() not in {"BASE_URL", "PYTHONPATH", "PYTHONHOME"}
        and not any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD"))
    }
    environment.update(
        PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1"
    )
    return environment


def _terminate(process):
    try:
        process.terminate()
    except (OSError, ValueError):
        pass


class ControlledProcess(BuiltinTools):
    """``BuiltinTools`` process execution constrained to an explicit allow-list.

    ``execute_command`` and ``run_python`` keep the inherited argv validation and
    workspace binding.  The launch itself uses ``shell=False``, the same
    credential-scrubbed environment as the builtin tools, a finite timeout and a
    per-stream output budget.  A process that exceeds the budget is terminated
    and reported as an error, so truncated output is never mistaken for complete
    output.  With no allowed command the capability is unavailable.
    """

    schema = PROCESS_SCHEMA

    def __init__(
        self,
        workspace,
        *,
        allowed_commands=(),
        timeout=15.0,
        max_output_bytes=DEFAULT_MAX_OUTPUT_BYTES,
    ):
        super().__init__(workspace, timeout=timeout)
        if isinstance(allowed_commands, str):
            raise TypeError("allowed_commands must be an iterable of executable strings")
        try:
            commands = tuple(allowed_commands)
        except TypeError as error:
            raise TypeError("allowed_commands must be an iterable of executable strings") from error
        keys = set()
        for command in commands:
            if not isinstance(command, str) or not command.strip() or "\x00" in command:
                raise ValueError("allowed commands must be non-empty strings")
            keys.add(_command_key(command, self.workspace.root))
        if not isinstance(max_output_bytes, int) or isinstance(max_output_bytes, bool):
            raise TypeError("max_output_bytes must be an integer")
        if not 1 <= max_output_bytes <= MAX_OUTPUT_BYTES_CAP:
            raise ValueError(
                f"max_output_bytes must be between 1 and {MAX_OUTPUT_BYTES_CAP}"
            )
        self.allowed_commands = frozenset(keys)
        self.max_output_bytes = max_output_bytes

    def authorizes(self, value):
        """Whether ``value`` resolves to an executable, allow-listed file."""

        program, _ = self._authorized_program(value)
        return program is not None

    def _authorized_program(self, value):
        """Return the verified canonical executable path, or an error message."""

        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            return None, f"Command is not allowed: {value}"
        try:
            program = _canonical_path(value, self.workspace.root)
        except (OSError, TypeError, ValueError):
            return None, f"Command is not allowed: {value}"
        if os.path.normcase(program) not in self.allowed_commands:
            return None, f"Command is not allowed: {value}"
        if not os.path.isfile(program):
            return None, f"Command executable does not exist: {value}"
        if not _is_executable(program):
            return None, f"Command file is not executable: {value}"
        return program, None

    def _run_process(self, command):
        if not self.allowed_commands:
            return ToolResult(
                "error",
                {
                    "returncode": None,
                    "stdout": "",
                    "stderr": "Process execution is disabled: no command is allowed.",
                    "truncated": False,
                },
            )
        program, error = self._authorized_program(command[0])
        if program is None:
            return ToolResult(
                "error",
                {
                    "returncode": None,
                    "stdout": "",
                    "stderr": error,
                    "truncated": False,
                },
            )
        # Launch exactly the canonical path that was checked against the
        # allow-list; never hand a bare program name to the system search path.
        return self._run_bounded([program, *command[1:]])

    def _run_bounded(self, command):
        try:
            process = subprocess.Popen(
                command,
                cwd=self.workspace.root,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_process_environment(),
                bufsize=0,
            )
        except (OSError, ValueError) as error:
            return ToolResult(
                "error",
                {
                    "returncode": None,
                    "stdout": "",
                    "stderr": str(error),
                    "truncated": False,
                },
            )

        outputs = {"stdout": b"", "stderr": b""}
        truncated = {"stdout": False, "stderr": False}
        guard = Lock()

        def read_stream(label, stream):
            chunks, total = [], 0
            try:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    with guard:
                        remaining = self.max_output_bytes - total
                        if remaining > 0:
                            taken = chunk[:remaining]
                            chunks.append(taken)
                            total += len(taken)
                        exceeded = len(chunk) > remaining
                        if exceeded:
                            truncated[label] = True
                    if exceeded:
                        _terminate(process)
                        break
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
                with guard:
                    outputs[label] = b"".join(chunks)

        readers = [
            Thread(target=read_stream, args=("stdout", process.stdout), daemon=True),
            Thread(target=read_stream, args=("stderr", process.stderr), daemon=True),
        ]
        for reader in readers:
            reader.start()

        timed_out = False
        try:
            returncode = process.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate(process)
            try:
                returncode = process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except (OSError, ValueError):
                    pass
                returncode = process.wait()

        for reader in readers:
            reader.join(timeout=5.0)
        if any(reader.is_alive() for reader in readers):
            for stream in (process.stdout, process.stderr):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
            for reader in readers:
                reader.join(timeout=1.0)

        with guard:
            # Match ``BuiltinTools`` text capture, which uses universal newlines.
            stdout = outputs["stdout"].decode("utf-8", errors="replace")
            stderr = outputs["stderr"].decode("utf-8", errors="replace")
            stdout = stdout.replace("\r\n", "\n").replace("\r", "\n")
            stderr = stderr.replace("\r\n", "\n").replace("\r", "\n")
            was_truncated = truncated["stdout"] or truncated["stderr"]

        data = {
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": was_truncated,
        }
        if timed_out:
            data["returncode"] = None
            data["error"] = f"Process timed out after {self.timeout} seconds."
            return ToolResult("error", data)
        if was_truncated:
            data["error"] = (
                f"Process output exceeded {self.max_output_bytes} bytes and was truncated."
            )
            return ToolResult("error", data)
        return ToolResult("success" if returncode == 0 else "error", data)


__all__ = [
    "ControlledProcess",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "ExtensionError",
    "ExtensionUnavailable",
    "LocalExtension",
    "LocalExtensionRegistry",
    "MAX_OUTPUT_BYTES_CAP",
    "PROCESS_SCHEMA",
    "extension_from",
]


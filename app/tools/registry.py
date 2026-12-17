# 来源：D:/Programs/Python/OOAD/Assignment1/agent.py:available_functions/dispatch（217–225、323–332 行），
# 以及 D:/Programs/Python/OOAD/Assignment1/support/assessment.py:validate_tool_interfaces（271–306 行）。
# 功能：保留注册、签名绑定和错误回传；增加内置 Schema 子集校验、默认拒绝和敏感工具审批。
# 后续：完整 JSON Schema/插件校验、持久化执行状态、幂等键和审批重放保护；当前不是持久化调度器。
import asyncio
import inspect
import json
import math
import os
import re
import sys
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from app.common.api.runtime import ApprovalService
from app.common.api.tool import Tool as AsyncTool
from app.common.api.tool import ToolResult as AsyncToolResult
from app.common.api.tool import ToolSpec
from app.common.exception import ToolError
from app.common.model.runtime import ApprovalRequest, ToolResult
from app.common.security import redact, redact_value
from app.tools.approval import DenyApproval
from app.tools.builtin import BuiltinTools
from app.tools.file_write import FileWrite
from app.tools.extensions import (
    DEFAULT_MAX_OUTPUT_BYTES,
    MAX_OUTPUT_BYTES_CAP,
    ControlledProcess,
    LocalExtension,
    LocalExtensionRegistry,
    extension_from,
)
from app.tools.http_tool import (
    DEFAULT_ALLOWED_SCHEMES,
    HTTP_DEFAULT_MAX_RESPONSE_BYTES,
    HTTP_DEFAULT_TIMEOUT,
    HTTP_MAX_RESPONSE_BYTES_CAP,
    HTTP_MAX_TIMEOUT,
    HTTP_NAME,
    HTTP_SCHEMA,
    HttpTool,
)
from app.tools.schemas import TOOL_SCHEMAS
from app.tools.search import SEARCH_NAME, SEARCH_SCHEMA, FileSearch
from app.tools.workspace import Workspace

SHELL_TOOLS = frozenset({"execute_command", "run_python"})


def _bool(value, label):
    if not isinstance(value, bool):
        raise TypeError(f"{label} must be a boolean")
    return value


def _strings(value, label):
    if isinstance(value, str):
        raise TypeError(f"{label} must be an iterable of strings")
    try:
        items = tuple(value)
    except TypeError as error:
        raise TypeError(f"{label} must be an iterable of strings") from error
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"{label} must contain only strings")
    return items


def _positive_timeout(value, label, maximum):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(f"{label} must be a number")
    timeout = float(value)
    if not math.isfinite(timeout) or not 0 < timeout <= maximum:
        raise ValueError(f"{label} must be positive and at most {maximum:g} seconds")
    return timeout


def _bounded_int(value, label, maximum):
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{label} must be an integer")
    if not 1 <= value <= maximum:
        raise ValueError(f"{label} must be between 1 and {maximum}")
    return value


@dataclass(frozen=True)
class ToolConfig:
    """Server-side local configuration for the managed tool catalog.

    Process and network access are off by default.  The Web layer still needs a
    per-request selection and an explicit user approval before a managed process
    or HTTP call is dispatched; this configuration only decides whether the
    capability may be exposed at all.
    """

    search_enabled: bool = True
    shell_enabled: bool = False
    shell_allowed_commands: tuple[str, ...] = ()
    shell_timeout: float = 15.0
    shell_max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    http_enabled: bool = False
    http_allowed_hosts: tuple[str, ...] = ()
    http_allowed_schemes: tuple[str, ...] = DEFAULT_ALLOWED_SCHEMES
    http_timeout: float = HTTP_DEFAULT_TIMEOUT
    http_max_response_bytes: int = HTTP_DEFAULT_MAX_RESPONSE_BYTES
    extensions: tuple = ()
    allowed_extensions: tuple[str, ...] | None = None

    def __post_init__(self):
        _bool(self.search_enabled, "search_enabled")
        _bool(self.shell_enabled, "shell_enabled")
        _bool(self.http_enabled, "http_enabled")
        object.__setattr__(self, "shell_allowed_commands",
                           _strings(self.shell_allowed_commands, "shell_allowed_commands"))
        object.__setattr__(self, "shell_timeout", _positive_timeout(
            self.shell_timeout, "shell_timeout", float("inf")))
        object.__setattr__(self, "shell_max_output_bytes", _bounded_int(
            self.shell_max_output_bytes, "shell_max_output_bytes", MAX_OUTPUT_BYTES_CAP))
        object.__setattr__(self, "http_allowed_hosts",
                           _strings(self.http_allowed_hosts, "http_allowed_hosts"))
        object.__setattr__(self, "http_allowed_schemes",
                           _strings(self.http_allowed_schemes, "http_allowed_schemes"))
        object.__setattr__(self, "http_timeout", _positive_timeout(
            self.http_timeout, "http_timeout", HTTP_MAX_TIMEOUT))
        object.__setattr__(self, "http_max_response_bytes", _bounded_int(
            self.http_max_response_bytes, "http_max_response_bytes",
            HTTP_MAX_RESPONSE_BYTES_CAP))
        extensions = self.extensions
        if extensions is None:
            extensions = ()
        elif isinstance(extensions, LocalExtension) or hasattr(extensions, "schema"):
            extensions = (extensions,)
        elif isinstance(extensions, Mapping):
            extensions = tuple(extensions.values())
        else:
            extensions = tuple(extensions)
        object.__setattr__(self, "extensions", extensions)
        if self.allowed_extensions is not None:
            object.__setattr__(self, "allowed_extensions",
                               _strings(self.allowed_extensions, "allowed_extensions"))

    @property
    def shell_available(self):
        return bool(self.shell_enabled and self.shell_allowed_commands)

    @property
    def http_available(self):
        return bool(self.http_enabled)

    @classmethod
    def from_mapping(cls, value):
        if isinstance(value, cls):
            return value
        if value is None:
            return cls()
        if isinstance(value, (str, os.PathLike)):
            path = Path(value).expanduser()
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError) as error:
                raise ValueError(f"Invalid tool configuration file: {error}") from error
            return cls.from_mapping(data)
        if not isinstance(value, Mapping):
            raise TypeError("tool_config must be a mapping, a path, or ToolConfig")
        known = {"search", "search_enabled", "shell", "http", "extensions",
                 "allowed_extensions", "shell_enabled", "shell_allowed_commands",
                 "shell_timeout", "shell_max_output_bytes", "http_enabled",
                 "http_allowed_hosts", "http_allowed_schemes", "http_timeout",
                 "http_max_response_bytes"}
        extra = set(value) - known
        if extra:
            raise ValueError(f"Unknown tool configuration fields: {sorted(extra)}")
        options = {}
        if "search_enabled" in value:
            options["search_enabled"] = _bool(value["search_enabled"], "search_enabled")
        if "search" in value:
            search = value["search"]
            if isinstance(search, bool):
                options["search_enabled"] = search
            elif isinstance(search, Mapping):
                extra = set(search) - {"enabled"}
                if extra:
                    raise ValueError(f"Unknown search settings: {sorted(extra)}")
                if "enabled" in search:
                    options["search_enabled"] = _bool(search["enabled"], "search.enabled")
            else:
                raise TypeError("search must be a boolean or mapping")
        if "shell" in value:
            shell = value["shell"]
            if isinstance(shell, bool):
                shell = {"enabled": shell}
            if not isinstance(shell, Mapping):
                raise TypeError("shell must be a mapping")
            allowed = {"enabled", "allowed_commands", "timeout", "max_output_bytes"}
            extra = set(shell) - allowed
            if extra:
                raise ValueError(f"Unknown shell settings: {sorted(extra)}")
            if "enabled" in shell:
                options["shell_enabled"] = _bool(shell["enabled"], "shell.enabled")
            if "allowed_commands" in shell:
                options["shell_allowed_commands"] = shell["allowed_commands"]
            if "timeout" in shell:
                options["shell_timeout"] = shell["timeout"]
            if "max_output_bytes" in shell:
                options["shell_max_output_bytes"] = shell["max_output_bytes"]
        for name in ("shell_enabled", "shell_allowed_commands", "shell_timeout",
                     "shell_max_output_bytes"):
            if name in value:
                options[name] = value[name]
        if "http" in value:
            http = value["http"]
            if isinstance(http, bool):
                http = {"enabled": http}
            if not isinstance(http, Mapping):
                raise TypeError("http must be a mapping")
            allowed = {"enabled", "allowed_hosts", "allowed_schemes", "timeout",
                       "max_response_bytes"}
            extra = set(http) - allowed
            if extra:
                raise ValueError(f"Unknown http settings: {sorted(extra)}")
            if "enabled" in http:
                options["http_enabled"] = _bool(http["enabled"], "http.enabled")
            if "allowed_hosts" in http:
                options["http_allowed_hosts"] = http["allowed_hosts"]
            if "allowed_schemes" in http:
                options["http_allowed_schemes"] = http["allowed_schemes"]
            if "timeout" in http:
                options["http_timeout"] = http["timeout"]
            if "max_response_bytes" in http:
                options["http_max_response_bytes"] = http["max_response_bytes"]
        for name in ("http_enabled", "http_allowed_hosts", "http_allowed_schemes",
                     "http_timeout", "http_max_response_bytes"):
            if name in value:
                options[name] = value[name]
        if "extensions" in value:
            options["extensions"] = value["extensions"]
        if "allowed_extensions" in value:
            options["allowed_extensions"] = value["allowed_extensions"]
        return cls(**options)


def coerce_tool_config(value):
    return ToolConfig.from_mapping(value)


def _env_flag(env, *names):
    for name in names:
        if name not in env:
            continue
        raw = str(env[name]).strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off", ""}:
            return False
        raise ValueError(f"{name} must be a boolean flag")
    return None


def _env_list(env, *names, pathsep=True):
    for name in names:
        if name not in env:
            continue
        raw = str(env[name]).strip()
        if raw.startswith("["):
            try:
                items = json.loads(raw)
            except ValueError as error:
                raise ValueError(f"{name} must be a JSON string array") from error
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise ValueError(f"{name} must be a JSON string array")
            return tuple(items)
        separators = r",\n;" + (re.escape(os.pathsep) if pathsep else "")
        return tuple(part.strip() for part in re.split("[" + separators + "]", raw)
                     if part.strip())
    return None


def load_tool_config(env=None):
    """Load the local tool configuration; unset capabilities stay disabled."""

    source = os.environ if env is None else env
    data = {}
    path = source.get("HARNESS_TOOL_CONFIG")
    if path:
        try:
            loaded = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise ValueError(f"Invalid tool configuration file: {error}") from error
        if not isinstance(loaded, dict):
            raise ValueError("Tool configuration file must contain a JSON object")
        data.update(loaded)
    overrides = {}
    search = _env_flag(source, "HARNESS_TOOL_SEARCH_ENABLED")
    if search is not None:
        overrides["search_enabled"] = search
    shell_enabled = _env_flag(source, "HARNESS_TOOL_SHELL_ENABLED", "HARNESS_SHELL_ENABLED")
    if shell_enabled is not None:
        overrides["shell_enabled"] = shell_enabled
    commands = _env_list(source, "HARNESS_TOOL_SHELL_ALLOWED_COMMANDS",
                         "HARNESS_SHELL_ALLOWED_COMMANDS", "HARNESS_ALLOWED_COMMANDS")
    if commands is not None:
        overrides["shell_allowed_commands"] = commands
    shell_timeout = source.get("HARNESS_TOOL_SHELL_TIMEOUT")
    if shell_timeout is not None:
        try:
            overrides["shell_timeout"] = float(shell_timeout)
        except ValueError as error:
            raise ValueError("HARNESS_TOOL_SHELL_TIMEOUT must be a number") from error
    shell_output = source.get("HARNESS_TOOL_SHELL_MAX_OUTPUT_BYTES")
    if shell_output is not None:
        try:
            overrides["shell_max_output_bytes"] = int(shell_output)
        except ValueError as error:
            raise ValueError("HARNESS_TOOL_SHELL_MAX_OUTPUT_BYTES must be an integer") from error
    http_enabled = _env_flag(source, "HARNESS_TOOL_HTTP_ENABLED", "HARNESS_HTTP_ENABLED")
    if http_enabled is not None:
        overrides["http_enabled"] = http_enabled
    hosts = _env_list(source, "HARNESS_TOOL_HTTP_ALLOWED_HOSTS",
                      "HARNESS_HTTP_ALLOWED_HOSTS", "HARNESS_ALLOWED_HOSTS",
                      pathsep=False)
    if hosts is not None:
        overrides["http_allowed_hosts"] = hosts
    schemes = _env_list(source, "HARNESS_TOOL_HTTP_ALLOWED_SCHEMES",
                        "HARNESS_HTTP_ALLOWED_SCHEMES")
    if schemes is not None:
        overrides["http_allowed_schemes"] = schemes
    http_timeout = source.get("HARNESS_TOOL_HTTP_TIMEOUT")
    if http_timeout is not None:
        try:
            overrides["http_timeout"] = float(http_timeout)
        except ValueError as error:
            raise ValueError("HARNESS_TOOL_HTTP_TIMEOUT must be a number") from error
    http_response = source.get("HARNESS_TOOL_HTTP_MAX_RESPONSE_BYTES")
    if http_response is not None:
        try:
            overrides["http_max_response_bytes"] = int(http_response)
        except ValueError as error:
            raise ValueError("HARNESS_TOOL_HTTP_MAX_RESPONSE_BYTES must be an integer") from error
    if overrides:
        data.update(overrides)
    return ToolConfig.from_mapping(data)


def validate_tool_interfaces(schemas, functions):
    errors, definitions = [], {}
    for item in schemas:
        spec = item.get("function", {})
        name = spec.get("name")
        if item.get("type") != "function" or not name or name in definitions:
            errors.append(f"Missing/duplicate/invalid tool name: {name!r}")
        definitions[name] = spec
    for name in set(functions) | set(definitions):
        function = functions.get(name)
        if not callable(function) or name not in definitions:
            errors.append(f"{name}: missing callable registration or JSON Schema")
            continue
        parameters = definitions[name].get("parameters", {})
        properties = parameters.get("properties", {})
        signature = inspect.signature(function)
        accepted = set(signature.parameters)
        needed = {key for key, value in signature.parameters.items() if value.default is inspect.Parameter.empty}
        required = set(parameters.get("required", []))
        if parameters.get("type") != "object" or set(properties) != accepted:
            errors.append(f"{name}: schema parameters do not match function signature")
        if not needed <= required <= accepted:
            errors.append(f"{name}: required fields do not match function signature")
    return errors


def validate_arguments(value, schema, path="arguments"):
    types = schema.get("type", "object")
    types = types if isinstance(types, list) else [types]
    matches = {"object": isinstance(value, dict), "array": isinstance(value, list),
               "string": isinstance(value, str), "null": value is None,
               "boolean": isinstance(value, bool),
               "integer": isinstance(value, int) and not isinstance(value, bool),
               "number": isinstance(value, (int, float)) and not isinstance(value, bool)}
    if not any(matches.get(kind, False) for kind in types):
        raise TypeError(f"{path} must have type {' or '.join(types)}")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        missing = set(schema.get("required", [])) - value.keys()
        if missing:
            raise ValueError(f"{path} missing required fields: {sorted(missing)}")
        if schema.get("additionalProperties") is False and value.keys() - properties.keys():
            raise ValueError(f"{path} has unexpected fields")
        for key, item in value.items():
            if key in properties:
                validate_arguments(item, properties[key], f"{path}.{key}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise ValueError(f"{path} has too few items")
        for index, item in enumerate(value):
            validate_arguments(item, schema.get("items", {}), f"{path}[{index}]")


class ToolRegistry:
    def __init__(self, schemas, functions, workspace, approval: ApprovalService | None = None, sensitive=()):
        self._schemas = deepcopy(schemas)
        self.functions = dict(functions)
        self.workspace = str(workspace)
        self.approval = approval if approval is not None else DenyApproval()
        self.sensitive = set(sensitive)
        errors = validate_tool_interfaces(self._schemas, self.functions)
        if self.sensitive - self.functions.keys():
            errors.append("Sensitive tools must be registered")
        if errors:
            raise ValueError("; ".join(errors))
        self.definitions = {item["function"]["name"]: item["function"] for item in self._schemas}

    @property
    def schemas(self):
        return deepcopy(self._schemas)

    def execute(self, call_id, name, arguments):
        try:
            function = self.functions[name]
            validate_arguments(arguments, self.definitions[name]["parameters"])
            inspect.signature(function).bind(**arguments)
            approved = None
            if name in self.sensitive:
                request = ApprovalRequest(call_id, name, deepcopy(arguments), self.workspace,
                                          f"{name}: " + json.dumps(arguments, ensure_ascii=False))
                approved = self.approval.approve(request) is True
                if not approved:
                    return ToolResult("denied", "Operation denied. Stop without retrying or using another tool.", False)
            result = function(**arguments)
            if not isinstance(result, ToolResult):
                result = ToolResult("success", result)
            result.approved = approved
            return result
        except Exception as error:
            return ToolResult("error", f"Tool error ({type(error).__name__}): {error}")


def _extension_from_item(item):
    if isinstance(item, LocalExtension):
        return item
    sensitive = getattr(item, "sensitive", False)
    return extension_from(item, sensitive=sensitive is True)


def _extension_registry(config, reserved):
    if not config.extensions:
        return LocalExtensionRegistry()
    if config.allowed_extensions is None:
        names = []
        for item in config.extensions:
            names.append(_extension_from_item(item).name)
        allowed = tuple(names)
    else:
        allowed = config.allowed_extensions
    registry = LocalExtensionRegistry(allowed=allowed)
    for item in config.extensions:
        extension = _extension_from_item(item)
        if extension.name in reserved:
            raise ValueError(f"Extension name conflicts with a built-in tool: {extension.name}")
        registry.register(extension)
    return registry


def create_builtin_registry(workspace, approval=None, timeout=15.0, *, tool_config=None):
    """Assemble built-ins, managed capabilities and local extensions.

    ``tool_config=None`` keeps the historical CLI behavior for the built-in
    process tools while still registering the search/HTTP schemas as unavailable
    capabilities.  The Web layer always passes a :class:`ToolConfig`, so managed
    Shell/HTTP stay disabled unless local configuration explicitly enables them.
    """

    scope = Workspace(workspace)
    managed = tool_config is not None
    config = coerce_tool_config(tool_config) if managed else ToolConfig()
    builtin = BuiltinTools(scope, timeout=timeout)
    search = FileSearch(scope, enabled=config.search_enabled if managed else True)
    http = HttpTool(
        config.http_allowed_hosts,
        allowed_schemes=config.http_allowed_schemes,
        timeout=config.http_timeout,
        max_response_bytes=config.http_max_response_bytes,
        enabled=bool(managed and config.http_enabled),
    )
    shell_available = bool(managed and config.shell_available)
    if managed:
        allowed_commands = config.shell_allowed_commands if shell_available else ()
        process = ControlledProcess(
            scope,
            allowed_commands=allowed_commands,
            timeout=config.shell_timeout,
            max_output_bytes=config.shell_max_output_bytes,
        )
        process_functions = {
            "execute_command": process.execute_command,
            "run_python": process.run_python,
        }
        # Use the dispatch check for availability too: a configured path must
        # be allowed and executable. Python requires the current interpreter.
        execute_available = any(process.authorizes(path) for path in allowed_commands)
        run_python_available = process.authorizes(sys.executable)
    else:
        process_functions = {
            "execute_command": builtin.execute_command,
            "run_python": builtin.run_python,
        }
        execute_available = run_python_available = True
    http_available = bool(managed and config.http_enabled)
    search_available = bool(config.search_enabled if managed else True)
    reserved = {item["function"]["name"] for item in TOOL_SCHEMAS} | {SEARCH_NAME, HTTP_NAME}
    extensions = _extension_registry(config, reserved) if managed else LocalExtensionRegistry()
    exported = extensions.export()
    functions = {
        "read_file": builtin.read_file,
        "write_file": builtin.write_file,
        "list_files": builtin.list_files,
        **process_functions,
        SEARCH_NAME: search.search_files,
        HTTP_NAME: http.http_get,
    }
    schemas = list(TOOL_SCHEMAS) + [SEARCH_SCHEMA, HTTP_SCHEMA]
    for item in exported["schemas"]:
        name = item["function"]["name"]
        schemas.append(item)
        functions[name] = exported["functions"][name]
    available_tools = {
        "read_file", "write_file", "list_files", *exported["functions"],
    }
    if search_available:
        available_tools.add(SEARCH_NAME)
    if execute_available:
        available_tools.add("execute_command")
    if run_python_available:
        available_tools.add("run_python")
    if http_available:
        available_tools.add(HTTP_NAME)
    sensitive = {"write_file"}
    if execute_available:
        sensitive.add("execute_command")
    if run_python_available:
        sensitive.add("run_python")
    if http_available:
        sensitive.add(HTTP_NAME)
    sensitive |= set(exported["sensitive"])
    registry = ToolRegistry(schemas, functions, scope.root, approval, sensitive=sensitive)
    registry.config = config
    registry.available_tools = frozenset(available_tools)
    registry.search_enabled = search_available
    registry.shell_enabled = bool({"execute_command", "run_python"} & available_tools)
    registry.http_enabled = http_available
    registry.extension_names = frozenset(exported["functions"])
    return registry


# ---------------------------------------------------------------------------
# 异步端口实现（供 app.core.config.container 组合根与异步 TurnEngine 使用）
# ---------------------------------------------------------------------------


class _FunctionTool:
    """将同步内置工具函数用 ``asyncio.to_thread`` 包装为异步 ``Tool`` 端口。"""

    def __init__(self, spec: ToolSpec, function: Callable[..., ToolResult]) -> None:
        self.spec = spec
        self._function = function

    async def execute(self, arguments: Mapping[str, Any]) -> AsyncToolResult:
        result = await asyncio.to_thread(self._function, **arguments)
        return AsyncToolResult(
            result.status,
            result.data,
            receipt=getattr(result, "receipt", None),
        )

    async def rollback(self, receipt: str) -> AsyncToolResult:
        del receipt
        raise ToolError(f"{self.spec.name} cannot be rolled back")


class _AsyncFileWriteTool:
    """将可补偿的 ``FileWrite`` 包装为异步 ``Tool`` 端口（含凭据与回滚）。"""

    def __init__(self, spec: ToolSpec, writer: FileWrite) -> None:
        self.spec = spec
        self._writer = writer

    async def execute(self, arguments: Mapping[str, Any]) -> AsyncToolResult:
        result = await asyncio.to_thread(self._writer.write, **arguments)
        return AsyncToolResult(
            result.status,
            result.data,
            receipt=getattr(result, "receipt", None),
        )

    async def rollback(self, receipt: str) -> AsyncToolResult:
        result = await asyncio.to_thread(self._writer.rollback, receipt)
        return AsyncToolResult(result.status, result.data)


class DefaultToolRegistry:
    """实现 ``app.common.api.tool_registry.ToolRegistry`` 异步端口。

    只做参数校验与执行，不弹审批、不返回 ``denied``；同名重复注册直接抛 ``ToolError``，
    保持运行期工具身份与 schema 顺序稳定（供 prefix cache 复用）。
    """

    def __init__(self) -> None:
        self._tools: dict[str, AsyncTool] = {}
        self._schemas: dict[str, dict[str, Any]] = {}

    @property
    def schemas(self) -> list[dict[str, Any]]:
        return deepcopy(list(self._schemas.values()))

    def register(self, tool: AsyncTool) -> None:
        spec = tool.spec
        if not spec.name or spec.name in self._tools:
            raise ToolError(f"Missing or duplicate tool name: {spec.name!r}")
        if spec.parameters.get("type") != "object":
            raise ToolError(f"{spec.name}: tool parameters must use an object schema")
        self._schemas[spec.name] = {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": deepcopy(dict(spec.parameters)),
            },
        }
        self._tools[spec.name] = tool

    def get(self, name: str) -> AsyncTool:
        try:
            return self._tools[name]
        except KeyError as error:
            raise ToolError(f"Unknown tool: {name}") from error

    async def execute(
        self, call_id: str, name: str, arguments: Mapping[str, Any]
    ) -> AsyncToolResult:
        del call_id
        tool = self.get(name)
        try:
            values = dict(arguments)
            validate_arguments(values, self._schemas[name]["function"]["parameters"])
            result = await tool.execute(values)
        except Exception as error:  # noqa: BLE001 - 工具业务/参数失败折叠为 error 观察
            return AsyncToolResult(
                "error",
                redact(f"Tool {name} failed ({type(error).__name__}): {error}"),
            )
        if not isinstance(result, AsyncToolResult) or result.status not in {"success", "error"}:
            return AsyncToolResult("error", f"Tool {name} returned an invalid status")
        if result.status == "error":
            return AsyncToolResult("error", redact_value(result.data))
        return result


def create_async_builtin_registry(workspace, timeout: float = 15.0) -> DefaultToolRegistry:
    """构建符合 ``app.common.api.tool_registry.ToolRegistry`` 端口的默认异步注册表。"""
    scope = Workspace(workspace)
    builtin = BuiltinTools(scope, timeout=timeout)
    search = FileSearch(scope, enabled=True)
    writer = FileWrite(scope)
    functions = {
        item["function"]["name"]: getattr(builtin, item["function"]["name"])
        for item in TOOL_SCHEMAS
    }
    functions[SEARCH_NAME] = search.search_files
    schemas = list(TOOL_SCHEMAS) + [SEARCH_SCHEMA]
    errors = validate_tool_interfaces(schemas, functions)
    if errors:
        raise ToolError("; ".join(errors))
    registry = DefaultToolRegistry()
    for item in schemas:
        spec = ToolSpec(**item["function"])
        if spec.name == "write_file":
            tool: AsyncTool = _AsyncFileWriteTool(spec, writer)
        else:
            tool = _FunctionTool(spec, functions[spec.name])
        registry.register(tool)
    return registry

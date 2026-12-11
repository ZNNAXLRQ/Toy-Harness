# 来源：D:/Programs/Python/OOAD/Assignment1/agent.py:tools（130–216 行）。
# 功能：定义文件、搜索、版本化编辑和进程工具及其 JSON Schema。
# 后续：扩展插件元数据、风险级别和 Schema 版本；本文件不负责授权。
READ_ONLY_TOOLS = frozenset({"read_file", "read_file_lines", "list_files", "read_file_version", "search_text"})
FILE_WRITE_TOOLS = frozenset({"write_file", "replace_text"})

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "read_file", "description": "Read a UTF-8 text file inside the configured workspace.",
        "parameters": {"type": "object", "properties": {
            "file_path": {"type": "string", "description": "Workspace-relative or in-workspace absolute file path"}},
            "required": ["file_path"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "read_file_lines", "description": "Read a bounded, one-based range of UTF-8 lines from a file inside the configured workspace.",
        "parameters": {"type": "object", "properties": {
            "file_path": {"type": "string", "description": "Workspace-relative or in-workspace absolute file path"},
            "start_line": {"type": "integer", "minimum": 1, "description": "One-based first line; defaults to 1"},
            "max_lines": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Maximum number of lines to return; defaults to 50"}},
            "required": ["file_path"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "write_file", "description": "Create or replace a complete UTF-8 text file. For shared edits, supply the version from read_file_version.",
        "parameters": {"type": "object", "properties": {
            "file_path": {"type": "string", "description": "File path inside the workspace"},
            "content": {"type": "string", "description": "Complete replacement text"},
            "expected_version": {"type": "string", "description": "Version from read_file_version; use missing to create only if absent"}},
            "required": ["file_path", "content"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "list_files", "description": "Recursively list files and directories, including empty directories; paths are relative to the requested directory.",
        "parameters": {"type": "object", "properties": {
            "directory": {"type": "string", "description": "Workspace directory to inspect recursively"}},
            "required": ["directory"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "execute_command", "description": "Execute an argv list only after host approval; not a shell and not a sandbox.",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                        "description": "Executable and each argument as separate strings; no shell expansion"}},
            "required": ["command"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "run_python", "description": "Run a workspace Python file with the current interpreter after host approval; capture real process output.",
        "parameters": {"type": "object", "properties": {
            "file_path": {"type": "string", "description": "Python file inside the workspace"},
            "args": {"type": ["array", "null"], "items": {"type": "string"},
                     "description": "Optional script arguments; omit or use null for none"}},
            "required": ["file_path"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "search_text", "description": "Find a literal, case-sensitive substring in UTF-8 workspace files; returns paths, line numbers and previews.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Non-empty text to find on a single line"},
            "directory": {"type": "string", "description": "Workspace directory; defaults to ."},
            "max_results": {"type": "integer", "description": "Maximum matches from 1 to 100; defaults to 50"}},
        "required": ["query"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "read_file_version", "description": "Read exact UTF-8 text and its version together. A missing file returns version missing and null content.",
        "parameters": {"type": "object", "properties": {
            "file_path": {"type": "string", "description": "File path inside the workspace"}},
        "required": ["file_path"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "replace_text", "description": "Replace exactly one occurrence in a UTF-8 file. Use the version from read_file_version; reread on version_conflict.",
        "parameters": {"type": "object", "properties": {
            "file_path": {"type": "string", "description": "File path inside the workspace"},
            "old_text": {"type": "string", "description": "Exact non-empty text occurring once in this version"},
            "new_text": {"type": "string", "description": "Replacement text; may be empty"},
            "expected_version": {"type": "string", "description": "Version from read_file_version"}},
        "required": ["file_path", "old_text", "new_text", "expected_version"], "additionalProperties": False}}},
]

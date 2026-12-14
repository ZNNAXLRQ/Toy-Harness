"""Workspace-scoped literal search over file names and UTF-8 text.

The search reuses :class:`app.tools.workspace.Workspace` for every path check, so
parent traversal, absolute escapes and links/reparse points are rejected before
a file is opened.  It never invokes an external search program and never reads
more than the configured per-file and total output budgets.

This is a new capability: it stays disabled until a caller explicitly builds it
with ``enabled=True`` and, in the extension registry, its name is in the
explicit allow scope.  Tool-directory assembly belongs to the wiring layer.
"""

from app.common.model.runtime import ToolResult
from app.tools.workspace import Workspace

SEARCH_NAME = "search_files"
SEARCH_MAX_QUERY_CHARS = 200
SEARCH_MAX_RESULTS_CAP = 200
SEARCH_MAX_FILE_BYTES_CAP = 1024 * 1024
SEARCH_MAX_FILES_CAP = 10000
SEARCH_MAX_OUTPUT_CHARS_CAP = 256 * 1024
SEARCH_SNIPPET_CHARS = 300

SEARCH_SCHEMA = {
    "type": "function",
    "function": {
        "name": SEARCH_NAME,
        "description": (
            "Search file names and UTF-8 text inside one workspace directory. "
            "Results and output are bounded; links and paths outside the "
            "workspace are never searched."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Literal text to look for; no regular expressions",
                },
                "directory": {
                    "type": "string",
                    "description": "Workspace-relative directory to search recursively",
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Match case exactly when true (default false)",
                },
                "max_results": {
                    "type": ["integer", "null"],
                    "description": "Optional lower result cap; null uses the server limit",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}


def _bounded_int(value, label, minimum, maximum):
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{label} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}")
    return value


class FileSearch:
    """Bounded, link-safe search inside one explicit workspace."""

    schema = SEARCH_SCHEMA

    def __init__(
        self,
        workspace,
        *,
        enabled=False,
        max_results=50,
        max_file_bytes=256 * 1024,
        max_files=2000,
        max_output_chars=64 * 1024,
    ):
        if not isinstance(workspace, Workspace):
            raise TypeError("workspace must be a Workspace")
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean")
        self.workspace = workspace
        self.enabled = enabled
        self.max_results = _bounded_int(max_results, "max_results", 1, SEARCH_MAX_RESULTS_CAP)
        self.max_file_bytes = _bounded_int(
            max_file_bytes, "max_file_bytes", 1, SEARCH_MAX_FILE_BYTES_CAP
        )
        self.max_files = _bounded_int(max_files, "max_files", 1, SEARCH_MAX_FILES_CAP)
        self.max_output_chars = _bounded_int(
            max_output_chars, "max_output_chars", 1, SEARCH_MAX_OUTPUT_CHARS_CAP
        )

    def search_files(self, query, directory=".", case_sensitive=False, max_results=None):
        """Search one workspace directory and return bounded match records."""

        if not self.enabled:
            return ToolResult("error", "File search is disabled: it was not explicitly enabled.")
        try:
            needle = self._validate_query(query, case_sensitive)
            if not isinstance(directory, str) or not directory.strip():
                raise ValueError("directory must be a non-empty string")
            if not isinstance(case_sensitive, bool):
                raise TypeError("case_sensitive must be a boolean")
            limit = self.max_results
            if max_results is not None:
                limit = min(
                    _bounded_int(max_results, "max_results", 1, SEARCH_MAX_RESULTS_CAP),
                    self.max_results,
                )

            root = self.workspace.resolve_directory(directory)
            matches, scanned, skipped, output_chars = [], 0, 0, 0
            truncated = False
            pending = [root]

            while pending and not truncated:
                current = pending.pop(0)
                try:
                    entries = sorted(current.iterdir(), key=lambda item: item.name.casefold())
                except OSError:
                    skipped += 1
                    continue
                subdirectories = []
                for entry in entries:
                    try:
                        path = self.workspace.resolve(str(entry))
                    except (OSError, ValueError):
                        # Links, reparse points and races are skipped, not followed.
                        skipped += 1
                        continue
                    relative = path.relative_to(root).as_posix()
                    if path.is_dir():
                        subdirectories.append(path)
                        continue
                    if not path.is_file():
                        skipped += 1
                        continue
                    scanned += 1
                    if scanned > self.max_files:
                        truncated = True
                        break
                    if self._matches(path.name, needle, case_sensitive):
                        if len(matches) >= limit:
                            truncated = True
                            break
                        matches.append(
                            {"path": relative, "line": None, "text": relative, "match": "path"}
                        )
                    found, used, overflow = self._search_file(
                        path, relative, needle, case_sensitive, limit - len(matches)
                    )
                    matches.extend(found)
                    output_chars += used
                    truncated = overflow or output_chars > self.max_output_chars
                    if truncated:
                        break
                if not truncated:
                    pending.extend(subdirectories)

            base = root.relative_to(self.workspace.root).as_posix() or "."
            return ToolResult(
                "success",
                {
                    "query": query,
                    "directory": base,
                    "matches": matches,
                    "truncated": truncated,
                    "scanned_files": scanned,
                    "skipped_files": skipped,
                },
            )
        except (OSError, UnicodeError, TypeError, ValueError) as error:
            return ToolResult("error", f"Error searching files: {error}")

    def _validate_query(self, query, case_sensitive):
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        if not query.strip():
            raise ValueError("query must not be empty")
        if len(query) > SEARCH_MAX_QUERY_CHARS or "\x00" in query:
            raise ValueError(
                f"query must contain at most {SEARCH_MAX_QUERY_CHARS} characters and no NUL"
            )
        return query if case_sensitive else query.casefold()

    @staticmethod
    def _matches(text, needle, case_sensitive):
        return needle in (text if case_sensitive else text.casefold())

    def _search_file(self, path, relative, needle, case_sensitive, limit):
        """Return ``(matches, output_chars, truncated)`` for one regular file."""

        if limit <= 0:
            return [], 0, True
        try:
            size = path.stat().st_size
        except OSError:
            return [], 0, False
        if size > self.max_file_bytes:
            return [], 0, False
        try:
            # Read one byte past the budget so a file that grew after the stat
            # check is skipped instead of being loaded without a bound.
            with path.open("rb") as handle:
                data = handle.read(self.max_file_bytes + 1)
        except OSError:
            return [], 0, False
        if len(data) > self.max_file_bytes:
            return [], 0, False
        if b"\x00" in data[:8192]:
            return [], 0, False
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return [], 0, False

        matches, used = [], 0
        for number, line in enumerate(text.splitlines(), 1):
            if not self._matches(line, needle, case_sensitive):
                continue
            if len(matches) >= limit:
                return matches, used, True
            snippet = line[:SEARCH_SNIPPET_CHARS]
            used += len(snippet)
            if used > self.max_output_chars:
                return matches, used, True
            matches.append(
                {"path": relative, "line": number, "text": snippet, "match": "content"}
            )
        return matches, used, False


__all__ = ["FileSearch", "SEARCH_NAME", "SEARCH_SCHEMA"]

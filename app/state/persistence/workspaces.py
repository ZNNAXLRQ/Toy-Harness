"""Minimal persistent workspace registry and session ownership.

A workspace is a canonical directory inside the launch root.  Workspace ids
are stable database ids; ``path_key`` is the platform-normalized directory used
to deduplicate registration and to group sessions by their fixed ``sessions.cwd``.
The registry never rewrites a session's directory when the default changes and
never hides stale history: a directory that disappeared stays listed but new
runs and new sessions are refused explicitly.
"""

import os
from pathlib import Path

from app.common.exception import StateError
from app.tools.workspace import Workspace

from .database import Database, operation
from .records import get, insert, now, require

WORKSPACE_NAME_MAX = 120


class WorkspaceError(StateError, ValueError):
    """A workspace request that must be rejected with a stable public code."""

    code = "workspace_error"
    http_status = 409


class WorkspaceInvalid(WorkspaceError):
    """A path or name that is not a legal, authorized workspace."""

    code = "invalid_workspace"
    http_status = 422


class WorkspaceCreationError(WorkspaceInvalid):
    code = "workspace_creation_failed"


class WorkspaceExists(WorkspaceError):
    code = "workspace_exists"


class WorkspaceUnavailable(WorkspaceError):
    """A registered directory that can no longer be used for a new run."""

    code = "workspace_unavailable"


def workspace_key(path):
    """Return the platform comparison key for a canonical directory path."""

    return os.path.normcase(os.path.normpath(str(path)))


def session_cwd_keys(root, cwd):
    """Candidate workspace keys for a session's fixed ``cwd``, in priority order.

    Registered workspaces store a canonical absolute ``path_key``.  Sessions
    written before canonicalization may hold a relative path (for example
    ``team``) or a canonical absolute path whose directory has since been
    removed.  The raw key is tried first so a stale canonical path keeps its
    owner; then the path is joined to the launch root without touching the
    filesystem; finally the link-checked canonical directory is tried when it
    still exists.
    """

    if not isinstance(cwd, (str, os.PathLike)):
        return ()
    text = os.fspath(cwd)
    if not isinstance(text, str) or not text.strip():
        return ()
    keys = [workspace_key(text)]
    lexical = text
    if not os.path.isabs(lexical):
        if not root:
            return tuple(keys)
        lexical = os.path.join(os.fspath(root), lexical)
    lexical = workspace_key(os.path.normpath(lexical))
    if lexical not in keys:
        keys.append(lexical)
    try:
        resolved = workspace_key(_canonical_directory(root, text))
    except WorkspaceError:
        pass
    else:
        if resolved not in keys:
            keys.append(resolved)
    return tuple(keys)


def _canonical_directory(root, value):
    """Resolve ``value`` to an existing directory under ``root``.

    ``Workspace`` already rejects outside paths, parent traversal and links /
    Windows reparse points; this wrapper maps those failures to one stable
    workspace error and additionally requires the target to be a directory.
    """

    if not isinstance(value, (str, os.PathLike)):
        raise WorkspaceInvalid("Workspace path must be a string")
    text = os.fspath(value)
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise WorkspaceInvalid("Workspace path must be a non-empty string")
    if not root:
        raise WorkspaceInvalid("No authorized workspace root is configured")
    try:
        return Workspace(root).resolve_directory(text)
    except (OSError, TypeError, ValueError) as exc:
        raise WorkspaceInvalid(
            "Workspace must be an existing directory inside the launch root"
        ) from exc


def _validate_name(value, *, fallback=None):
    if value is None:
        value = fallback
    if not isinstance(value, str):
        raise WorkspaceInvalid("Workspace name must be a string")
    name = value.strip()
    if (not name or len(name) > WORKSPACE_NAME_MAX
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in name)):
        raise WorkspaceInvalid("Workspace name must be a non-empty single-line label")
    return name


def workspace_view(row):
    """Project a workspace row without changing its stored identity."""

    return {
        "id": row.id,
        "name": row.name,
        "path": row.path,
        "path_key": row.path_key,
        "default": bool(row.is_default),
        "is_default": bool(row.is_default),
        "root": bool(getattr(row, "root", False)),
        "available": getattr(row, "available", None),
        "unavailable_reason": getattr(row, "unavailable_reason", None),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


class WorkspaceStore(Database):
    """SQLite workspace store; also mixed into :class:`SqliteStore`.

    The methods use the shared ``Database`` transaction machinery, so a caller
    can rename, change the default and create a session in one transaction.
    """

    def __init__(self, path, *, workspace=None, root=None):
        super().__init__(path, workspace=workspace or root)

    def _decorate(self, row):
        if row is None:
            return None
        row.root = False
        try:
            target = _canonical_directory(self.workspace, row.path)
            launch_root = _canonical_directory(self.workspace, ".")
        except WorkspaceError as exc:
            row.available = False
            row.unavailable_reason = exc.code
        else:
            row.available = True
            row.unavailable_reason = None
            row.root = workspace_key(target) == workspace_key(launch_root)
        return row

    def _require_available(self, row):
        try:
            return str(_canonical_directory(self.workspace, row.path))
        except WorkspaceError as exc:
            raise WorkspaceUnavailable(
                f"Workspace directory is unavailable: {row.path}"
            ) from exc

    @operation(write=True)
    def register_workspace(self, db, path, *, name=None, create=False):
        """Register one canonical directory, returning the same id on repeat.

        The launch root is registered by passing it explicitly; any existing
        subdirectory below it is accepted.  A repeat registration does not
        rename an existing workspace (use :meth:`rename_workspace`).
        """

        if create:
            # Explicit creation is limited to one new child of the authorized root.
            if (not isinstance(path, str) or not path.strip() or path in (".", "..")
                    or path.endswith((".", " ")) or any(c in path for c in '/\\:<>|"?*')
                    or any(ord(c) < 32 for c in path)):
                raise WorkspaceCreationError("Expected a folder name")
            _validate_name(name, fallback=path)
            root = _canonical_directory(self.workspace, ".")
            try:
                (root / path).mkdir()
            except FileExistsError as exc:
                raise WorkspaceExists("Folder already exists") from exc
            except (OSError, ValueError) as exc:
                raise WorkspaceCreationError("Cannot create folder") from exc
        target = _canonical_directory(self.workspace, path)
        key = workspace_key(target)
        existing = db.execute(
            "SELECT * FROM workspaces WHERE path_key=?", (key,)
        ).fetchone()
        if existing is not None:
            return self._decorate(existing)
        row = insert(
            db,
            "workspaces",
            path=str(target),
            root_path=str(target),
            path_key=key,
            name=_validate_name(name, fallback=target.name or str(target)),
            is_default=0,
            updated_at=now(),
        )
        for table in ("sessions", "turns", "checkpoints"):
            db.execute(f"UPDATE {table} SET workspace_id=? WHERE cwd=? AND workspace_id IS NULL",
                       (row.id, str(target)))
        return self._decorate(row)

    @operation()
    def get_workspace(self, db, workspace_id):
        return self._decorate(get(db, "workspaces", workspace_id))

    @operation()
    def list_workspaces(self, db):
        rows = db.execute(
            """SELECT * FROM workspaces
            ORDER BY is_default DESC, name COLLATE NOCASE, path"""
        ).fetchall()
        return [self._decorate(row) for row in rows]

    @operation(write=True)
    def rename_workspace(self, db, workspace_id, name):
        row = require(db, "workspaces", workspace_id)
        label = _validate_name(name, fallback=Path(row.path).name or row.path)
        db.execute(
            "UPDATE workspaces SET name=?, updated_at=? WHERE id=?",
            (label, now(), workspace_id),
        )
        return self._decorate(get(db, "workspaces", workspace_id))

    @operation(write=True)
    def set_default_workspace(self, db, workspace_id):
        row = require(db, "workspaces", workspace_id)
        self._require_available(row)
        stamp = now()
        # Clear first: the partial unique index allows exactly one default row.
        db.execute(
            "UPDATE workspaces SET is_default=0, updated_at=? WHERE is_default=1 AND id<>?",
            (stamp, workspace_id),
        )
        db.execute(
            "UPDATE workspaces SET is_default=1, updated_at=? WHERE id=?",
            (stamp, workspace_id),
        )
        return self._decorate(get(db, "workspaces", workspace_id))

    @operation(write=True)
    def clear_default_workspace(self, db):
        cursor = db.execute(
            "UPDATE workspaces SET is_default=0, updated_at=? WHERE is_default=1",
            (now(),),
        )
        return cursor.rowcount

    @operation()
    def default_workspace(self, db):
        return self._decorate(
            db.execute("SELECT * FROM workspaces WHERE is_default=1").fetchone()
        )

    def new_session_directory(self, db, *, cwd=None, workspace_id=None):
        """Resolve the actual directory for a session that is being created.

        An explicit workspace id wins, then an explicit ``cwd``, then the
        default workspace.  Without a registry entry the launch root remains
        the implicit fallback while it exists; a missing launch root is refused
        exactly like an unavailable default workspace.  The chosen path is
        copied into ``sessions.cwd`` and never changes afterwards.
        """

        if workspace_id is not None:
            row = require(db, "workspaces", workspace_id)
            target = self._require_available(row)
            if cwd is not None:
                requested = str(_canonical_directory(self.workspace, cwd))
                if workspace_key(requested) != row.path_key:
                    raise WorkspaceInvalid("Session directory differs from its workspace")
            return target
        if cwd is not None:
            return str(_canonical_directory(self.workspace, cwd))
        row = db.execute("SELECT * FROM workspaces WHERE is_default=1").fetchone()
        if row is not None:
            return self._require_available(row)
        if self.workspace:
            try:
                # The launch root is the target, so resolve the root's own
                # directory ('.') instead of its configured value.  A relative
                # launch root such as ``workspace`` would otherwise be joined to
                # itself and look like a missing ``workspace/workspace``.
                return str(_canonical_directory(self.workspace, "."))
            except WorkspaceError as exc:
                # A configured launch root that disappeared is as unusable as a
                # stale default workspace: history stays queryable, new sessions
                # are refused explicitly instead of pinning an unverified path.
                raise WorkspaceUnavailable(
                    f"Workspace directory is unavailable: {self.workspace}"
                ) from exc
        return None

    def _workspace_row_for_cwd(self, db, cwd):
        for key in session_cwd_keys(self.workspace, cwd):
            row = db.execute(
                "SELECT * FROM workspaces WHERE path_key=?", (key,)
            ).fetchone()
            if row is not None:
                return row
        return None

    @operation()
    def workspace_for_session(self, db, session_id):
        """Return the registered workspace owning the session's fixed cwd."""

        session = require(db, "sessions", session_id)
        if not session.cwd:
            return None
        return self._decorate(self._workspace_row_for_cwd(db, session.cwd))

    @operation()
    def list_workspace_sessions(self, db, workspace_id, *, limit=50):
        row = require(db, "workspaces", workspace_id)
        if limit is not None and limit <= 0:
            return []
        keys = {}
        sessions = []
        for session in db.execute(
            """SELECT * FROM sessions WHERE cwd IS NOT NULL
            ORDER BY updated_at DESC, rowid DESC"""
        ).fetchall():
            candidates = keys.get(session.cwd)
            if candidates is None:
                candidates = keys[session.cwd] = session_cwd_keys(
                    self.workspace, session.cwd
                )
            if row.path_key not in candidates:
                continue
            sessions.append(session)
            if limit is not None and len(sessions) >= limit:
                break
        return sessions

    @operation()
    def session_directory(self, db, session_id):
        """Return the fixed directory, refusing stale or unauthorized paths.

        The session row and its history are kept; only execution is refused.
        """

        session = require(db, "sessions", session_id)
        if not session.cwd:
            raise WorkspaceUnavailable("Session has no fixed workspace directory")
        try:
            return str(_canonical_directory(self.workspace, session.cwd))
        except WorkspaceError as exc:
            raise WorkspaceUnavailable(
                f"Session directory is unavailable: {session.cwd}"
            ) from exc

    @operation()
    def session_runnable(self, db, session_id):
        try:
            target = _canonical_directory(self.workspace, require(
                db, "sessions", session_id
            ).cwd)
        except WorkspaceError:
            return False
        return target is not None


__all__ = [
    "WORKSPACE_NAME_MAX",
    "WorkspaceError",
    "WorkspaceInvalid",
    "WorkspaceStore",
    "WorkspaceUnavailable",
    "session_cwd_keys",
    "workspace_key",
    "workspace_view",
]

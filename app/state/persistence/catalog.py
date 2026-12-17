"""Workspace ownership, user preferences and history queries."""

import json
from pathlib import Path
from urllib.parse import urlsplit

from app.common.exception import ConflictError, StateError
from app.common.security import redact_values

from .database import operation
from .records import insert, now, require


def encode_settings(settings):
    def mask(value):
        if isinstance(value, dict):
            return {
                key: "[REDACTED]"
                if key.lower().endswith(
                    (
                        "password",
                        "secret",
                        "token",
                        "api_key",
                        "apikey",
                        "authorization",
                    )
                )
                else mask(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [mask(item) for item in value]
        return value

    return json.dumps(redact_values(mask(settings or {})))


def directory(root, cwd=None):
    root = Path(root).expanduser().resolve()
    path = (root / (cwd or ".")).resolve()
    if not root.is_dir() or not path.is_dir() or not path.is_relative_to(root):
        raise StateError("Working directory must be inside the registered workspace")
    return str(path)


def workspace(db, root, *, name=None, description=None, git_remote=None, settings=None):
    path = Path(root).expanduser().resolve()
    existing = db.execute(
        "SELECT * FROM workspaces WHERE root_path=?", (str(path),)
    ).fetchone()
    if existing:
        return existing
    if git_remote:
        url = urlsplit(git_remote)
        git_remote = (
            f"{url.scheme}://{url.hostname}{url.path}"
            if url.hostname
            else git_remote.split("@")[-1].split("?")[0].split("#")[0]
        )
    return insert(
        db,
        "workspaces",
        name=name or path.name or str(path),
        root_path=str(path),
        description=description,
        git_remote=git_remote,
        settings_json=encode_settings(settings),
        updated_at=now(),
        last_opened_at=now(),
    )


def select_workspace(db, workspace_id, cwd=None):
    row = require(db, "workspaces", workspace_id)
    if row.is_archived:
        raise ConflictError("Workspace is archived")
    path = directory(row.root_path, cwd)
    db.execute(
        "UPDATE workspaces SET last_opened_at=? WHERE id=?", (now(), workspace_id)
    )
    return path


class Catalog:
    @operation(write=True)
    def create_workspace(self, db, root_path, **metadata):
        return workspace(db, directory(root_path), **metadata)

    @operation()
    def list_workspaces(self, db, *, include_archived=False):
        return db.execute(
            "SELECT * FROM workspaces WHERE ? OR is_archived=0 ORDER BY last_opened_at DESC,id",
            (include_archived,),
        ).fetchall()

    @operation(write=True)
    def archive_workspace(self, db, workspace_id, *, archived=True):
        require(db, "workspaces", workspace_id)
        db.execute(
            "UPDATE workspaces SET is_archived=?,updated_at=? WHERE id=?",
            (archived, now(), workspace_id),
        )
        return require(db, "workspaces", workspace_id)

    @operation()
    def list_session_overviews(
        self, db, *, workspace_id=None, archived=False, limit=50
    ):
        return db.execute(
            """SELECT * FROM v_session_overview WHERE (? IS NULL OR workspace_id=?)
          AND (archived_at IS NOT NULL)=? ORDER BY is_pinned DESC,last_activity_at DESC,id LIMIT ?""",
            (workspace_id, workspace_id, archived, limit),
        ).fetchall()

    @operation()
    def search_messages(self, db, keyword, *, session_id=None, limit=100):
        if not keyword.strip() or not 1 <= limit <= 1000:
            raise StateError("Provide a search term and a limit of 1–1000")
        return db.execute(
            """SELECT id,session_id,seq,turn_id,role,created_at FROM messages
            WHERE (? IS NULL OR session_id=?) AND instr(lower(content),lower(?))>0
            ORDER BY created_at DESC,rowid DESC LIMIT ?""",
            (session_id, session_id, keyword, limit),
        ).fetchall()

    @operation()
    def list_context_history(self, db, session_id, *, turn_id=None):
        return db.execute(
            """SELECT v.* FROM v_context_history v JOIN context_snapshots s ON s.id=v.id
            WHERE v.session_id=? AND (? IS NULL OR v.turn_id=?) ORDER BY s.rowid""",
            (session_id, turn_id, turn_id),
        ).fetchall()

    @operation()
    def execution_directory(self, db, session_id):
        row = db.execute(
            """SELECT cwd,workspace_id FROM turns WHERE session_id=? AND status IN
            ('running','paused','waiting_approval','queued')""",
            (session_id,),
        ).fetchone()
        if row is None:
            row = require(db, "sessions", session_id)
        if row.workspace_id:
            return directory(
                require(db, "workspaces", row.workspace_id).root_path, row.cwd
            )
        return row.cwd

    @operation()
    def list_approval_history(self, db, session_id, *, turn_id=None):
        return db.execute(
            """SELECT id,session_id,turn_id,step_id,call_id,tool_name,policy,risk_level,
          status,decided_by,decision_reason,created_at,decided_at,expires_at FROM approvals
          WHERE session_id=? AND (? IS NULL OR turn_id=?) ORDER BY rowid""",
            (session_id, turn_id, turn_id),
        ).fetchall()

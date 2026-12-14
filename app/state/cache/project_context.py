"""Persisted per-session snapshot of project instructions and local skills.

The snapshot is what makes a stable prefix actually stable across process
restarts: the session's AGENTS.md version and prefix hash are recorded, and the
exact content that produced them is retained.  Editing AGENTS.md later therefore
cannot silently rewrite the prefix of an existing session; a new session picks
up the new file.  The cache lives in the same SQLite database file and adds its
own table lazily, so older version-2 databases remain readable.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Lock

from app.common.api.agents_md_loader import AgentsDocument, SkillDocument

TABLE = "project_context_snapshots"


def _key(workspace) -> str:
    return os.path.normcase(os.path.realpath(str(workspace)))


def _to_json(document: AgentsDocument, prefix_hash: str | None) -> str:
    return json.dumps({
        "version": document.version,
        "content": document.content,
        "source": str(document.source) if document.source is not None else None,
        "skills": list(document.skills),
        "skill_documents": [
            {
                "name": skill.name,
                "description": skill.description,
                "content": skill.content,
                "version": skill.version,
                "source": str(skill.source) if skill.source is not None else None,
            }
            for skill in document.skill_documents
        ],
        "prefix_hash": prefix_hash,
    }, ensure_ascii=False, separators=(",", ":"))


def _from_json(text: str) -> AgentsDocument:
    payload = json.loads(text)
    documents = tuple(
        SkillDocument(
            name=item["name"],
            description=item.get("description", ""),
            content=item.get("content", ""),
            version=item.get("version", ""),
            source=Path(item["source"]) if item.get("source") else None,
        )
        for item in payload.get("skill_documents", ())
    )
    return AgentsDocument(
        version=payload.get("version", ""),
        content=payload.get("content", ""),
        source=Path(payload["source"]) if payload.get("source") else None,
        skills=tuple(payload.get("skills", ())),
        skill_documents=documents,
    )


class ProjectContextCache:
    """Small synchronous SQLite cache used only at the start of a Web turn."""

    _schema_lock = Lock()

    def __init__(self, path):
        self.path = Path(path) if path is not None else None
        if self.path is not None:
            self._ensure_schema()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _ensure_schema(self) -> None:
        with self._schema_lock:
            with closing(self._connect()) as db, db:
                db.execute(
                    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
                        session_id TEXT PRIMARY KEY,
                        workspace TEXT NOT NULL,
                        workspace_key TEXT NOT NULL,
                        version TEXT,
                        prefix_hash TEXT,
                        payload TEXT NOT NULL,
                        updated_at INTEGER
                    )"""
                )

    def get(self, session_id: str, workspace=None) -> AgentsDocument | None:
        if self.path is None:
            return None
        with closing(self._connect()) as db:
            row = db.execute(
                f"SELECT * FROM {TABLE} WHERE session_id=?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        if workspace is not None and row["workspace_key"] != _key(workspace):
            return None
        try:
            return _from_json(row["payload"])
        except (KeyError, TypeError, ValueError):
            return None

    def prefix_hash(self, session_id: str) -> str | None:
        if self.path is None:
            return None
        with closing(self._connect()) as db:
            row = db.execute(
                f"SELECT prefix_hash FROM {TABLE} WHERE session_id=?", (session_id,)
            ).fetchone()
        return row["prefix_hash"] if row is not None else None

    def put(self, session_id: str, workspace, document: AgentsDocument,
            prefix_hash: str | None = None) -> None:
        if self.path is None:
            return
        with closing(self._connect()) as db, db:
            db.execute(
                f"""INSERT INTO {TABLE}
                    (session_id, workspace, workspace_key, version, prefix_hash,
                     payload, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        workspace=excluded.workspace,
                        workspace_key=excluded.workspace_key,
                        version=excluded.version,
                        prefix_hash=excluded.prefix_hash,
                        payload=excluded.payload,
                        updated_at=excluded.updated_at""",
                (
                    session_id,
                    str(workspace),
                    _key(workspace),
                    document.version,
                    prefix_hash,
                    _to_json(document, prefix_hash),
                    time.time_ns() // 1_000_000,
                ),
            )

    def record_prefix(self, session_id: str, prefix_hash: str) -> None:
        if self.path is None:
            return
        with closing(self._connect()) as db, db:
            row = db.execute(
                f"SELECT payload FROM {TABLE} WHERE session_id=?", (session_id,)
            ).fetchone()
            if row is None:
                return
            try:
                document = _from_json(row["payload"])
            except (KeyError, TypeError, ValueError):
                return
            db.execute(
                f"UPDATE {TABLE} SET prefix_hash=?, payload=? WHERE session_id=?",
                (prefix_hash, _to_json(document, prefix_hash), session_id),
            )

    def load_or_lock(self, session_id: str, workspace, loader):
        """Return the session snapshot, loading and persisting it on first use."""

        document = self.get(session_id, workspace)
        if document is not None:
            return document, True
        document = loader.load(Path(workspace))
        try:
            self.put(session_id, workspace, document)
        except (OSError, sqlite3.Error):
            # The turn can still run from the in-memory snapshot; only restart
            # stability is lost if the cache is unavailable.
            pass
        return document, False

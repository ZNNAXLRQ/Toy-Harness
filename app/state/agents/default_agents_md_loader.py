"""Workspace-scoped AGENTS.md and local Skill discovery.

Only the session's fixed, server-authorized workspace is read.  A project file
can describe conventions and reference data; it can never grant a tool or turn
an approval requirement into direct execution.  Loading is synchronous because
it happens once when a session is created, not on the request hot path.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from app.common.api.agents_md_loader import AgentsDocument, SkillDocument

AGENTS_FILE = "AGENTS.md"
SKILL_FILE = "SKILL.md"
SKILL_ROOTS = (Path(".harness") / "skills", Path(".agents") / "skills", Path("skills"))
MAX_AGENTS_BYTES = 256 * 1024
MAX_SKILL_BYTES = 128 * 1024
SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
TRUNCATED = "\n…（内容过长，已截断）"


def _digest(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8", errors="replace"))
        digest.update(b"\x00")
    return digest.hexdigest()[:16]


def _inside(root: Path, candidate: Path) -> bool:
    try:
        real = Path(os.path.realpath(candidate))
        base = Path(os.path.realpath(root))
        return real == base or base in real.parents
    except (OSError, RuntimeError, ValueError):
        return False


def _read_text(path: Path, limit: int) -> str | None:
    try:
        with path.open("rb") as handle:
            raw = handle.read(limit + 1)
    except OSError:
        return None
    text = raw[:limit].decode("utf-8", errors="replace")
    if len(raw) > limit:
        text += TRUNCATED
    return text.replace("\x00", "")


def _front_matter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    fields: dict[str, str] = {}
    end = None
    for index in range(1, len(lines)):
        line = lines[index]
        if line.strip() == "---":
            end = index
            break
        if ":" in line:
            key, value = line.split(":", 1)
            key = key.strip().lower()
            if key in {"name", "description"}:
                fields[key] = value.strip().strip("\"'")
    if end is None:
        return {}, text
    return fields, "\n".join(lines[end + 1:]).lstrip("\r\n")


def _description(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped[:200]
    return ""


def _read_skill(path: Path, fallback_name: str) -> SkillDocument | None:
    text = _read_text(path, MAX_SKILL_BYTES)
    if text is None:
        return None
    fields, body = _front_matter(text)
    name = fields.get("name") or fallback_name
    if not SKILL_NAME.fullmatch(name):
        return None
    description = fields.get("description") or _description(body)
    return SkillDocument(
        name=name,
        description=description[:300],
        content=body,
        version=_digest(name, body),
        source=path,
    )


class DefaultAgentsMdLoader:
    """Read ``AGENTS.md`` and registered local skills from one workspace."""

    def load(self, workspace: Path) -> AgentsDocument:
        try:
            root = Path(os.path.realpath(workspace))
        except (OSError, RuntimeError, ValueError):
            return self._document("", None, [])
        if not root.is_dir():
            return self._document("", None, [])

        agents_path = root / AGENTS_FILE
        content = ""
        source = None
        if agents_path.is_file() and _inside(root, agents_path):
            loaded = _read_text(agents_path, MAX_AGENTS_BYTES)
            if loaded is not None:
                content = loaded
                source = agents_path

        skills: list[SkillDocument] = []
        seen: set[str] = set()
        for relative in SKILL_ROOTS:
            folder = root / relative
            if not folder.is_dir() or not _inside(root, folder):
                continue
            try:
                children = sorted(folder.iterdir(), key=lambda item: item.name.lower())
            except OSError:
                continue
            for child in children:
                if not child.is_dir() or not _inside(root, child):
                    continue
                candidate = child / SKILL_FILE
                if not candidate.is_file() or not _inside(root, candidate):
                    continue
                document = _read_skill(candidate, child.name)
                if document is None or document.name in seen:
                    continue
                seen.add(document.name)
                skills.append(document)
        return self._document(content, source, skills)

    @staticmethod
    def _document(
        content: str, source: Path | None, skills: list[SkillDocument]
    ) -> AgentsDocument:
        version = _digest(
            "agents-v1",
            content,
            *[part for skill in skills for part in (
                skill.name, skill.version, skill.description, skill.content
            )],
        )
        return AgentsDocument(
            version=version,
            content=content,
            source=source,
            skills=tuple(skill.name for skill in skills),
            skill_documents=tuple(skills),
        )

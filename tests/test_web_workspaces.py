"""Workspace registry: canonical registration, defaults, restart and ownership."""

import os
import sqlite3
import subprocess

import pytest

from app.common.exception import NotFoundError, StateError
from app.state.persistence.store import SqliteStore
from app.state.persistence.workspaces import (
    WorkspaceInvalid,
    WorkspaceUnavailable,
    workspace_key,
    workspace_view,
)

BASE_V2_SCHEMA = """
CREATE TABLE sessions (
    cwd TEXT, id TEXT PRIMARY KEY, title TEXT, status TEXT,
    agents_md_version TEXT, prefix_hash TEXT, created_at INTEGER, updated_at INTEGER
);
CREATE TABLE messages (
    turn_id TEXT, step_id TEXT, model_call_id TEXT, id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL,
    content TEXT, tool_call_id TEXT, created_at INTEGER
);
CREATE TABLE tool_calls (id TEXT PRIMARY KEY, session_id TEXT, tool_name TEXT);
CREATE TABLE approvals (id TEXT PRIMARY KEY, session_id TEXT, call_id TEXT);
PRAGMA user_version=2;
"""


def make_directory_link(target, link):
    """Create a directory link (symlink or Windows junction) for the test."""

    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (NotImplementedError, OSError):
        pass
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0:
            pytest.skip("directory links are not available to this test user")
        return
    pytest.skip("directory links are not available to this test user")


def create_workspace_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    return root


async def test_register_workspaces_deduplicates_canonical_paths(tmp_path):
    root = create_workspace_root(tmp_path)
    alpha = root / "Alpha"
    alpha.mkdir()
    store = SqliteStore(tmp_path / "state.db", workspace=root)

    first = await store.register_workspace(alpha)
    assert first.path == str(alpha.resolve())
    assert first.path_key == workspace_key(alpha)
    assert first.name == "Alpha"
    assert first.is_default == 0
    assert first.available is True

    # The same canonical directory is one workspace, even with a trailing
    # separator or a different requested label.  Renaming is explicit.
    again = await store.register_workspace(str(alpha) + os.sep, name="Other")
    assert again.id == first.id
    assert again.name == "Alpha"
    assert len(await store.list_workspaces()) == 1

    if os.name == "nt":
        upper = await store.register_workspace(str(alpha).upper())
        assert upper.id == first.id

    nested = root / "Alpha" / "nested"
    nested.mkdir()
    second = await store.register_workspace(nested)
    assert second.id != first.id
    assert [row.path for row in await store.list_workspaces()] == [
        str(alpha.resolve()),
        str(nested.resolve()),
    ]


async def test_rename_and_default_survive_restart(tmp_path):
    root = create_workspace_root(tmp_path)
    alpha, beta = root / "alpha", root / "beta"
    alpha.mkdir()
    beta.mkdir()
    path = tmp_path / "state.db"
    store = SqliteStore(path, workspace=root)
    a = await store.register_workspace(alpha)
    b = await store.register_workspace(beta, name="Beta workspace")

    renamed = await store.rename_workspace(a.id, "  Renamed Alpha  ")
    assert renamed.name == "Renamed Alpha"
    with pytest.raises(WorkspaceInvalid):
        await store.rename_workspace(a.id, "   ")
    with pytest.raises(NotFoundError):
        await store.rename_workspace("missing", "nope")
    assert (await store.default_workspace()) is None
    assert (await store.set_default_workspace(b.id)).is_default == 1
    assert (await store.default_workspace()).id == b.id

    reopened = SqliteStore(path, workspace=root)
    rows = await reopened.list_workspaces()
    assert [(row.id, row.name, row.is_default) for row in rows] == [
        (b.id, "Beta workspace", 1),
        (a.id, "Renamed Alpha", 0),
    ]
    assert (await reopened.get_workspace(a.id)).path == str(alpha.resolve())
    assert (await reopened.default_workspace()).id == b.id

    assert await reopened.clear_default_workspace() == 1
    assert (await reopened.default_workspace()) is None
    assert await reopened.clear_default_workspace() == 0

    assert (await reopened.set_default_workspace(a.id)).is_default == 1
    assert (await reopened.default_workspace()).id == a.id
    assert (await reopened.get_workspace(b.id)).is_default == 0


async def test_sessions_keep_their_workspace_when_default_changes(tmp_path):
    root = create_workspace_root(tmp_path)
    alpha, beta = root / "alpha", root / "beta"
    alpha.mkdir()
    beta.mkdir()
    path = tmp_path / "state.db"
    store = SqliteStore(path, workspace=root)
    a = await store.register_workspace(alpha)
    b = await store.register_workspace(beta)
    await store.set_default_workspace(a.id)

    first = await store.create_session(title="first")
    assert first.cwd == str(alpha.resolve())
    assert (await store.workspace_for_session(first.id)).id == a.id
    assert (await store.session_directory(first.id)) == str(alpha.resolve())

    await store.set_default_workspace(b.id)
    second = await store.create_session(title="second")
    assert second.cwd == str(beta.resolve())
    assert (await store.workspace_for_session(second.id)).id == b.id

    explicit = await store.create_session(workspace_id=a.id)
    assert explicit.cwd == str(alpha.resolve())
    by_cwd = await store.create_session(cwd=beta)
    assert by_cwd.cwd == str(beta.resolve())
    with pytest.raises(StateError):
        await store.update_session(first.id, cwd=str(beta))

    # The old session row and its ownership are fixed; only new sessions see
    # the new default.
    await store.set_default_workspace(a.id)
    reopened = SqliteStore(path, workspace=root)
    assert (await reopened.load_session(first.id)).cwd == str(alpha.resolve())
    assert (await reopened.load_session(second.id)).cwd == str(beta.resolve())
    assert (await reopened.workspace_for_session(first.id)).id == a.id
    assert (await reopened.workspace_for_session(second.id)).id == b.id
    assert [row.id for row in await reopened.list_workspace_sessions(a.id)] == [
        explicit.id,
        first.id,
    ]
    assert [row.id for row in await reopened.list_workspace_sessions(b.id)] == [
        by_cwd.id,
        second.id,
    ]
    # Matching happens in the existing time order before the limit is applied.
    assert [
        row.id for row in await reopened.list_workspace_sessions(a.id, limit=1)
    ] == [explicit.id]

    with pytest.raises(WorkspaceInvalid):
        await store.create_session(workspace_id=a.id, cwd=beta)
    with pytest.raises(NotFoundError):
        await store.create_session(workspace_id="missing")


async def test_registration_after_session_claims_existing_history(tmp_path):
    root = create_workspace_root(tmp_path)
    path = tmp_path / "state.db"
    store = SqliteStore(path, workspace=root)
    session = await store.create_session()
    # No registry row yet, but the session already owns the launch root.
    assert session.cwd == str(root.resolve())
    assert (await store.workspace_for_session(session.id)) is None

    row = await store.register_workspace(root, name="Launch root")
    reopened = SqliteStore(path, workspace=root)
    owner = await reopened.workspace_for_session(session.id)
    assert owner.id == row.id
    assert owner.name == "Launch root"
    assert workspace_view(owner)["default"] is False


async def test_legacy_relative_cwd_keeps_owner_and_listing(tmp_path):
    root = create_workspace_root(tmp_path)
    team_dir = root / "team"
    team_dir.mkdir()
    path = tmp_path / "state.db"
    store = SqliteStore(path, workspace=root)
    session = await store.create_session(title="legacy")
    await store.append_message(session.id, "user", "old history")
    other = await store.create_session(title="other")
    # An older build stored the directory relative to the launch root.
    with sqlite3.connect(path) as db:
        db.execute("UPDATE sessions SET cwd='team' WHERE id=?", (session.id,))
    team = await store.register_workspace(team_dir, name="Team")
    launch = await store.register_workspace(root, name="Launch root")

    reopened = SqliteStore(path, workspace=root)
    owner = await reopened.workspace_for_session(session.id)
    assert (owner.id, owner.available) == (team.id, True)
    assert [row.id for row in await reopened.list_workspace_sessions(team.id)] == [
        session.id
    ]
    launch_ids = [row.id for row in await reopened.list_workspace_sessions(launch.id)]
    assert session.id not in launch_ids
    assert other.id in launch_ids
    assert (await reopened.workspace_for_session(other.id)).id == launch.id
    assert [message.content for message in await reopened.list_messages(session.id)] == [
        "old history"
    ]

    # A relative legacy path whose directory vanished keeps its owner and its
    # listing, but cannot run.
    team_dir.rmdir()
    stale = await reopened.workspace_for_session(session.id)
    assert (stale.id, stale.available) == (team.id, False)
    assert [row.id for row in await reopened.list_workspace_sessions(team.id)] == [
        session.id
    ]
    assert await reopened.session_runnable(session.id) is False
    with pytest.raises(WorkspaceUnavailable):
        await reopened.session_directory(session.id)


async def test_invalid_directory_keeps_history_but_refuses_new_runs(tmp_path):
    root = create_workspace_root(tmp_path)
    alpha = root / "alpha"
    alpha.mkdir()
    store = SqliteStore(tmp_path / "state.db", workspace=root)
    row = await store.register_workspace(alpha, name="Alpha")
    await store.set_default_workspace(row.id)
    session = await store.create_session(title="before delete")
    await store.append_message(session.id, "user", "keep this history")

    alpha.rmdir()

    listed = await store.list_workspaces()
    assert [(item.id, item.available, item.unavailable_reason) for item in listed] == [
        (row.id, False, "invalid_workspace")
    ]
    owner = await store.workspace_for_session(session.id)
    assert (owner.id, owner.available) == (row.id, False)
    # A stale canonical absolute path keeps a queryable owner and listing.
    assert [item.id for item in await store.list_workspace_sessions(row.id)] == [
        session.id
    ]
    assert await store.session_runnable(session.id) is False
    with pytest.raises(WorkspaceUnavailable):
        await store.session_directory(session.id)
    with pytest.raises(WorkspaceUnavailable):
        await store.create_session()
    with pytest.raises(WorkspaceUnavailable):
        await store.set_default_workspace(row.id)

    # The session row and its messages are retained.  Renaming the stale entry
    # is allowed because it does not start a run.
    assert (await store.load_session(session.id)).cwd == str(alpha.resolve())
    assert [message.content for message in await store.list_messages(session.id)] == [
        "keep this history"
    ]
    assert (await store.rename_workspace(row.id, "Offline Alpha")).name == "Offline Alpha"

    alpha.mkdir()
    assert await store.session_runnable(session.id) is True
    assert (await store.list_workspaces())[0].available is True


async def test_relative_launch_root_resolves_implicit_session_to_itself(
        tmp_path, monkeypatch):
    launch = tmp_path / "launch"
    launch.mkdir()
    root = launch / "workspace"
    root.mkdir()
    monkeypatch.chdir(launch)
    path = launch / "state.db"
    store = SqliteStore(path, workspace="workspace")

    registered = await store.register_workspace(".")
    assert registered.path == str(root.resolve())
    session = await store.create_session(title="implicit")
    # The implicit fallback is the launch root itself; it must not be joined to
    # the relative value again and become ``workspace/workspace``.
    assert session.cwd == str(root.resolve())
    assert (await store.workspace_for_session(session.id)).id == registered.id
    assert await store.session_runnable(session.id) is True
    await store.append_message(session.id, "user", "keep this history")

    reopened = SqliteStore(path, workspace="workspace")
    assert (await reopened.load_session(session.id)).cwd == str(root.resolve())
    owner = await reopened.workspace_for_session(session.id)
    assert (owner.id, owner.available) == (registered.id, True)
    assert [row.id for row in await reopened.list_workspace_sessions(registered.id)] == [
        session.id
    ]
    assert await reopened.session_runnable(session.id) is True

    root.rmdir()

    with pytest.raises(WorkspaceUnavailable):
        await reopened.create_session(title="new")
    assert len(await reopened.list_sessions()) == 1
    assert [message.content for message in await reopened.list_messages(session.id)] == [
        "keep this history"
    ]
    assert (await reopened.load_session(session.id)).cwd == str(root.resolve())
    assert await reopened.session_runnable(session.id) is False


async def test_missing_implicit_root_refuses_new_sessions_and_keeps_history(tmp_path):
    root = create_workspace_root(tmp_path)
    path = tmp_path / "state.db"
    store = SqliteStore(path, workspace=root)
    session = await store.create_session(title="implicit")
    await store.append_message(session.id, "user", "keep this history")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM workspaces").fetchone()[0] == 0
        before = db.execute("SELECT count(*) FROM sessions").fetchone()[0]

    root.rmdir()

    # A missing launch root without a default registry entry is refused exactly
    # like a stale default workspace.
    with pytest.raises(WorkspaceUnavailable):
        await store.create_session(title="new")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == before
    assert len(await store.list_sessions()) == before
    assert [message.content for message in await store.list_messages(session.id)] == [
        "keep this history"
    ]
    assert (await store.load_session(session.id)).cwd == str(root.resolve())
    assert await store.session_runnable(session.id) is False
    with pytest.raises(WorkspaceUnavailable):
        await store.session_directory(session.id)
    assert (await store.workspace_for_session(session.id)) is None

    # A state-only database without any launch root keeps its independent
    # contract and can still create sessions.
    plain = SqliteStore(tmp_path / "plain.db")
    assert (await plain.create_session(title="independent")).cwd is None


async def test_outside_file_traversal_and_links_are_rejected(tmp_path):
    root = create_workspace_root(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    nested = root / "nested"
    nested.mkdir()
    file_path = root / "file.txt"
    file_path.write_text("not a directory", encoding="utf-8")
    store = SqliteStore(tmp_path / "state.db", workspace=root)

    assert (await store.register_workspace(root)).path == str(root.resolve())
    for value in (outside, file_path, "../outside", "nested/../../outside", ""):
        with pytest.raises(WorkspaceInvalid):
            await store.register_workspace(value)
    with pytest.raises(WorkspaceInvalid):
        await store.create_session(cwd=outside)
    with pytest.raises(WorkspaceInvalid):
        await store.create_session(cwd="../outside")

    link = root / "outside-link"
    make_directory_link(outside, link)
    with pytest.raises(WorkspaceInvalid):
        await store.register_workspace(link)
    inside_link = root / "inside-link"
    make_directory_link(nested, inside_link)
    with pytest.raises(WorkspaceInvalid):
        await store.register_workspace(inside_link)


async def test_version_two_database_gains_workspace_registry_without_losing_rows(tmp_path):
    root = create_workspace_root(tmp_path)
    path = tmp_path / "legacy-v2.db"
    with sqlite3.connect(path) as db:
        db.executescript(BASE_V2_SCHEMA)
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?)",
            (str(root), "legacy", "old", "idle", None, None, 10, 20),
        )

    store = SqliteStore(path, workspace=root)
    with sqlite3.connect(path) as db:
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "workspaces" in tables
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT title FROM sessions WHERE id='legacy'").fetchone()[0] == "old"

    row = await store.register_workspace(root)
    assert (await store.workspace_for_session("legacy")).id == row.id
    assert (await store.session_directory("legacy")) == str(root.resolve())

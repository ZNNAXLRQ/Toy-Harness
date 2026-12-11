"""Run SQLite work outside the event loop. Explicit transactions belong to one task."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from app.common.exception import StateError

from .migrations import migrate


def record(cursor, values):
    fields = dict(zip((column[0] for column in cursor.description), values))
    if fields.get("reversible") is not None:
        fields["reversible"] = bool(fields["reversible"])
    return SimpleNamespace(**fields)


def operation(*, write=False):
    def decorate(method):
        @wraps(method)
        async def wrapped(self, *args, **kwargs):
            def invoke(connection):
                try:
                    return method(self, connection, *args, **kwargs)
                except sqlite3.IntegrityError as exc:
                    raise StateError(str(exc)) from exc

            active = self._active.get()
            if active and active[0] is asyncio.current_task():
                return await worker(self._savepoint, active[1], invoke)
            return await worker(self._run, write, invoke)

        return wrapped

    return decorate


async def worker(fn, *args):
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class Database:
    def __init__(self, path, *, workspace=None):
        self.workspace = str(workspace) if workspace else None
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._active = ContextVar("sqlite_transaction", default=None)
        schema = Path(__file__).resolve().parents[3] / "schema.sql"
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.row_factory = None
            migrate(db, self.path, schema.read_text(encoding="utf-8"))

    def _connect(self):
        db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        db.row_factory = record
        return db

    def _run(self, write, invoke):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            return invoke(db)

    @staticmethod
    def _savepoint(db, invoke):
        name = "s" + uuid4().hex
        db.execute(f"SAVEPOINT {name}")
        try:
            return invoke(db)
        except BaseException:
            db.execute(f"ROLLBACK TO {name}")
            raise
        finally:
            db.execute(f"RELEASE {name}")

    @asynccontextmanager
    async def transaction(self):
        active = self._active.get()
        if active and active[0] is asyncio.current_task():
            db = active[1]
            name = "s" + uuid4().hex
            await worker(db.execute, f"SAVEPOINT {name}")
            try:
                yield
            except BaseException:
                await worker(db.execute, f"ROLLBACK TO {name}")
                raise
            finally:
                await worker(db.execute, f"RELEASE {name}")
            return
        with closing(self._connect()) as db:
            await worker(db.execute, "BEGIN IMMEDIATE")
            token = self._active.set((asyncio.current_task(), db))
            try:
                yield
                await worker(db.commit)
            finally:
                self._active.reset(token)

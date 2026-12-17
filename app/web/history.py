"""Read-only session history routes. Mount with app.include_router(history_router(store))."""

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sse_starlette.sse import EventSourceResponse

from app.common.exception import ConflictError, NotFoundError, StateError
from app.common.security import redact_values


def event_data(row):
    data = vars(row).copy()
    data["payload"] = json.loads(data.pop("payload_json"))
    return data


async def replay(store, session_id, cursor, *, follow=True):
    """Poll committed rows only. The same cursor works for catch-up and live updates."""
    while True:
        batch = await store.list_events(session_id, after_event_seq=cursor)
        for row in batch:
            cursor = row.event_seq
            yield {
                "id": str(cursor),
                "event": row.event_type,
                "data": json.dumps(event_data(row), ensure_ascii=False),
            }
        if not batch:
            if not follow:
                return
            await asyncio.sleep(0.25)


class SessionEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = None
    workspace_id: str | None = None
    cwd: str | None = None
    approval_policy: Literal["default", "always"] | None = None
    is_pinned: bool | None = None
    archived_at: int | None = None


def history_router(store):
    router = APIRouter(prefix="/api/sessions")

    @router.get("")
    async def sessions(limit: int = Query(50, ge=1, le=1000)):
        return [redact_values(vars(row)) for row in await store.list_sessions(limit)]

    async def check(session_id):
        if await store.load_session(session_id) is None:
            raise HTTPException(404, "Unknown session")

    @router.get("/overview")
    async def overview(
        workspace_id: str | None = None,
        archived: bool = False,
        limit: int = Query(50, ge=1, le=1000),
    ):
        return [
            redact_values(vars(row))
            for row in await store.list_session_overviews(
                workspace_id=workspace_id, archived=archived, limit=limit
            )
        ]

    @router.get("/workspaces")
    async def workspaces():
        return [redact_values(vars(row)) for row in await store.list_workspaces()]

    @router.get("/search")
    async def search(
        q: str = Query(min_length=1),
        session_id: str | None = None,
        limit: int = Query(100, ge=1, le=1000),
    ):
        if not q.strip():
            raise HTTPException(422, "Missing search text")
        return [
            vars(row)
            for row in await store.search_messages(
                q, session_id=session_id, limit=limit
            )
        ]

    @router.get("/{session_id}/contexts")
    async def contexts(session_id: str, turn_id: str | None = None):
        await check(session_id)
        return [
            redact_values(vars(row))
            for row in await store.list_context_history(session_id, turn_id=turn_id)
        ]

    @router.get("/{session_id}/requirements")
    async def requirements(session_id: str, version: int | None = Query(None, ge=0)):
        await check(session_id)
        try:
            return redact_values(
                await store.load_requirements(session_id, version=version)
            )
        except NotFoundError as exc:
            raise HTTPException(404, "Unknown version") from exc

    @router.get("/{session_id}/tools")
    async def tools(session_id: str, turn_id: str | None = None):
        await check(session_id)
        return [
            redact_values(vars(row))
            for row in await store.list_tool_history(session_id, turn_id=turn_id)
        ]

    @router.get("/{session_id}/approvals")
    async def approvals(session_id: str, turn_id: str | None = None):
        await check(session_id)
        return [
            redact_values(vars(row))
            for row in await store.list_approval_history(session_id, turn_id=turn_id)
        ]

    @router.get("/{session_id}/audits")
    async def audits(session_id: str, limit: int = Query(100, ge=1, le=1000)):
        await check(session_id)
        return [
            redact_values(vars(row))
            for row in await store.query_audits(session_id=session_id, limit=limit)
        ]

    @router.get("/{session_id}/subagents")
    async def subagents(session_id: str):
        await check(session_id)
        return [
            redact_values(vars(row))
            for row in await store.list_subagent_runs(session_id)
        ]

    @router.get("/{session_id}/checkpoints")
    async def checkpoints(session_id: str):
        await check(session_id)
        return [
            redact_values(vars(row)) for row in await store.list_checkpoints(session_id)
        ]

    @router.get("/{session_id}/turns")
    async def turns(
        session_id: str,
        after_turn_no: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=1000),
    ):
        await check(session_id)
        return [
            vars(row)
            for row in await store.list_turns(
                session_id, after_turn_no=after_turn_no, limit=limit
            )
        ]

    @router.get("/{session_id}/turns/{turn_id}/steps")
    async def steps(session_id: str, turn_id: str):
        if not await store.get_turn(session_id, turn_id):
            raise HTTPException(404, "Unknown turn")
        return [vars(row) for row in await store.list_steps(turn_id)]

    @router.get("/{session_id}/messages")
    async def messages(
        session_id: str,
        after_seq: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=1000),
    ):
        await check(session_id)
        rows = await store.list_messages(session_id, after_seq=after_seq, limit=limit)
        result = []
        for row in rows:
            item = vars(row).copy()
            if row.role == "tool":
                try:
                    payload = json.loads(row.content)
                except (TypeError, ValueError):
                    payload = None
                if isinstance(payload, dict):
                    payload.pop("receipt", None)
                    item["content"] = json.dumps(payload, ensure_ascii=False)
            result.append(redact_values(item))
        return result

    @router.get("/{session_id}/usage")
    async def usage(session_id: str):
        await check(session_id)
        return vars(await store.get_session_usage(session_id))

    @router.get("/{session_id}/model-calls")
    async def model_calls(session_id: str, turn_id: str | None = None):
        await check(session_id)
        return [
            vars(row)
            for row in await store.list_model_calls(session_id, turn_id=turn_id)
        ]

    @router.get("/{session_id}/events/history")
    async def events(
        session_id: str,
        turn_id: str | None = None,
        after_event_seq: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=1000),
    ):
        await check(session_id)
        return [
            event_data(row)
            for row in await store.list_events(
                session_id, after_event_seq, limit, turn_id=turn_id
            )
        ]

    @router.get("/{session_id}/events")
    async def stream(
        session_id: str,
        after_event_seq: int = Query(0, ge=0),
        last_event_id: int = Header(0, ge=0),
        follow: bool = True,
    ):
        await check(session_id)
        return EventSourceResponse(
            replay(
                store, session_id, max(after_event_seq, last_event_id), follow=follow
            )
        )

    return router


def session_edit_router(store):
    """Mount in the local workspace app with its existing same-origin checks."""
    router = APIRouter(prefix="/api/sessions")

    @router.patch("/{session_id}")
    async def edit(session_id: str, body: SessionEdit):
        changes = body.model_dump(exclude_unset=True)
        if any(
            value is None and key not in {"title", "archived_at"}
            for key, value in changes.items()
        ):
            raise HTTPException(422, "Invalid empty setting")
        try:
            return redact_values(
                vars(await store.update_session(session_id, **changes))
            )
        except ConflictError as exc:
            raise HTTPException(409, exc.message) from exc
        except NotFoundError as exc:
            raise HTTPException(404, exc.message) from exc
        except StateError as exc:
            raise HTTPException(422, exc.message) from exc

    return router


def create_history_app():
    """Local, read-only API for the configured database, independent of model credentials."""
    from fastapi import FastAPI

    from app.core.config.settings import load_settings
    from app.state.persistence.factory import create_stores

    state, _ = create_stores(load_settings())
    app = FastAPI(title="Toy Harness history")
    app.include_router(history_router(state))
    return app

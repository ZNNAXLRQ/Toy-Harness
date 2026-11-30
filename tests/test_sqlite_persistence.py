import asyncio
import json

import pytest

from app.common.api.llm_provider import ModelResponse, ModelToolCall
from app.common.api.state_store import ToolCallStatus
from app.common.exception import ConflictError
from app.core.config.settings import HarnessSettings
from app.state.persistence.factory import create_stores
from app.state.persistence.store import SqliteStore


async def test_review_survives_reopen_and_stale_review_cannot_overwrite(tmp_path):
    path = tmp_path / "state.db"
    store = SqliteStore(path)
    sid = (await store.create_session()).id
    msg = await store.append_message(sid, "user", "只改 src，不改测试")
    rule = dict(
        source_seq=msg.seq, exact_text="不改测试", kind="constraint", scope="session"
    )
    review = await store.review_requirements(
        sid, base_version=0, reviewed_seqs=[msg.seq], changes=[rule]
    )
    reopened = SqliteStore(path)
    assert await reopened.load_requirements(sid) == review
    with pytest.raises(ConflictError):
        await reopened.review_requirements(
            sid, base_version=0, reviewed_seqs=[], changes=[]
        )
    checkpoints = await reopened.list_checkpoints(sid)
    assert len(checkpoints) == 1
    assert json.loads(checkpoints[0].state_json)["requirements_version"] == 1


async def test_independent_stores_claim_once_and_recover_unknown(tmp_path):
    path = tmp_path / "state.db"
    first = SqliteStore(path)
    second = SqliteStore(path)
    sid = (await first.create_session()).id
    await first.append_message(sid, "user", "run")
    await first.record_assistant_turn(
        sid, ModelResponse(tool_calls=[ModelToolCall("c1", "tool", "{}")])
    )
    results = await asyncio.gather(
        *(
            store.claim_tool_call(
                "c1",
                from_status=ToolCallStatus.PENDING,
                to_status=ToolCallStatus.DISPATCHED,
            )
            for store in (first, second)
        )
    )
    assert sorted(results) == [False, True]
    reopened = SqliteStore(path)
    assert (await reopened.peek_open_turn(sid)).notes["in_flight"] == ["c1"]
    assert (await reopened.load_open_turn(sid)).notes["unknown_calls"] == ["c1"]
    assert await reopened.load_open_turn(sid) is None


async def test_factory_opens_configured_database(tmp_path):
    settings = HarnessSettings()
    settings.database.path = str(tmp_path / "configured.db")
    state, _ = create_stores(settings)
    session = await state.create_session(title="factory")
    reopened, _ = create_stores(settings)
    assert (await reopened.load_session(session.id)).title == "factory"

"""SQLite history read model: turns, steps, events cursor, approvals, audits, usage."""

import json

import pytest

from app.common.api.llm_provider import ModelResponse, ModelToolCall
from app.common.api.state_store import ApprovalDecision, ToolCallStatus
from app.common.api.tool import ToolResult
from app.state.persistence.store import SqliteStore


def _tool_response(*call_ids, tokens=0, content="calling"):
    return ModelResponse(
        content=content,
        tool_calls=[
            ModelToolCall(id=identifier, name="write_file", arguments="{}")
            for identifier in call_ids
        ],
        tokens=tokens,
    )


async def test_turn_history_survives_reopen_with_events_and_usage(tmp_path):
    path = tmp_path / "session.db"
    store = SqliteStore(path, workspace=tmp_path)
    sid = (await store.create_session(title="history")).id
    await store.start_turn(sid, "save")

    first = await store.begin_model(sid, "fake", "model-a")
    await store.record_assistant_turn(
        sid, _tool_response("c1", tokens=11), model_call_id=first
    )
    assert await store.claim_tool_call(
        "c1", from_status=ToolCallStatus.PENDING, to_status=ToolCallStatus.DISPATCHED
    )
    await store.finish_tool_call(
        "c1", ToolResult("success", {"stdout": "ok"}, receipt="bak-1")
    )
    second = await store.begin_model(sid, "fake", "model-a")
    await store.record_assistant_turn(
        sid, ModelResponse(content="done", tokens=7), model_call_id=second
    )
    before = await store.list_events(sid)

    reopened = SqliteStore(path)
    (turn,) = await reopened.list_turns(sid)
    assert (
        turn.turn_no,
        turn.status,
        turn.total_tokens,
        turn.call_count,
        turn.unknown_calls,
        turn.inferred,
    ) == (1, "completed", 18, 2, 0, 0)
    assert turn.finished_at >= turn.started_at and turn.cwd == str(tmp_path)

    messages = await reopened.list_messages(sid)
    assert [message.role for message in messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert all(message.turn_id == turn.id for message in messages)
    assert await reopened.get_receipt("c1") == "bak-1"

    calls = await reopened.list_model_calls(sid)
    assert [(call.status, call.total_tokens, call.model) for call in calls] == [
        ("completed", 11, "model-a"),
        ("completed", 7, "model-a"),
    ]
    steps = await reopened.list_steps(turn.id)
    assert [step.step_type for step in steps] == ["model", "tool", "model"]
    assert all(step.finished_at is not None for step in steps)

    usage = await reopened.get_session_usage(sid)
    assert (usage.call_count, usage.total_tokens, usage.unknown_calls) == (2, 18, 0)

    # Cursor: sequence is contiguous, a mid cursor returns exactly the tail, and the
    # committed watermark never replays old events after a restart.
    assert [event.event_seq for event in before] == list(range(1, len(before) + 1))
    assert all(event.turn_id == turn.id for event in before if event.turn_id)
    assert before[-1].event_type == "turn_completed"
    tail = await reopened.list_events(sid, before[2].event_seq)
    assert [event.event_seq for event in tail] == [
        event.event_seq for event in before[3:]
    ]
    assert await reopened.list_events(sid, before[-1].event_seq) == []


async def test_decided_approval_resumes_after_restart_and_writes_audit(tmp_path):
    path = tmp_path / "approval.db"
    store = SqliteStore(path, workspace=tmp_path)
    sid = (await store.create_session(title="approval")).id
    await store.start_turn(sid, "write it")
    await store.record_assistant_turn(sid, _tool_response("c1"))
    call = (await store.list_tool_calls(sid))[0]
    approval = await store.record_approval_request(
        sid, call.id, call.tool_name, call.arguments, "needs approval"
    )
    await store.decide_approval(approval.id, ApprovalDecision.APPROVED, actor="teacher")

    reopened = SqliteStore(path)
    state = await reopened.load_open_turn(sid)
    assert state is not None
    assert state.status.value == "waiting_approval"
    assert state.pending_call_id == "c1"
    assert state.pending_approval_id == approval.id
    assert await reopened.list_pending_approvals(sid) == []

    history = (await reopened.list_tool_history(sid))[0]
    assert history.approval_id == approval.id
    assert history.approval_status == "approved"
    assert history.observation_id is None

    audits = await reopened.query_audits(session_id=sid)
    assert [(row.action, row.actor) for row in audits] == [
        ("approval_decided", "teacher")
    ]
    assert json.loads(audits[0].detail)["approval_id"] == approval.id

    events = await reopened.list_events(sid)
    assert [event.event_type for event in events].count("approval_requested") == 1
    assert [event.event_type for event in events].count("approval_approved") == 1


async def test_subagent_run_history_aggregates_tokens(tmp_path):
    store = SqliteStore(tmp_path / "sub.db", workspace=tmp_path)
    sid = (await store.create_session()).id
    await store.start_turn(sid, "delegate")
    await store.save_run(
        "child", sid, context_json=json.dumps({"prompt": "inspect"})
    )
    call = await store.begin_model(sid, "fake", "child-model", run_id="child")
    await store.finish_model(call, ModelResponse(content="child", tokens=3))
    await store.update_run(
        "child", status="success", result_json=json.dumps({"summary": "ok"})
    )

    (run,) = await store.list_subagent_runs(sid)
    assert (run.id, run.status, run.total_tokens, run.call_count) == (
        "child",
        "success",
        3,
        1,
    )
    assert json.loads(run.result_json)["summary"] == "ok"
    assert (await store.load_run("child")).finished_at is not None


async def test_turn_pagination_and_interrupted_model_is_unknown(tmp_path):
    path = tmp_path / "paging.db"
    store = SqliteStore(path)
    sid = (await store.create_session()).id
    for index in range(3):
        await store.start_turn(sid, str(index))
        call_id = await store.begin_model(sid, "fake", "model-a")
        await store.record_assistant_turn(
            sid, ModelResponse(content=f"ok{index}", tokens=2), model_call_id=call_id
        )

    turns = await store.list_turns(sid)
    assert [turn.turn_no for turn in turns] == [1, 2, 3]
    tail = await store.list_turns(sid, after_turn_no=1)
    assert [turn.turn_no for turn in tail] == [2, 3]

    # A crash leaves a running model call; the restart marks it interrupted, which
    # shows up as an unknown call in session usage instead of silently counting 0.
    await store.start_turn(sid, "crash")
    await store.begin_model(sid, "fake", "model-a")
    reopened = SqliteStore(path)
    await reopened.resume_history(sid)

    calls = await reopened.list_model_calls(sid)
    assert (calls[-1].status, calls[-1].total_tokens) == ("interrupted", None)
    usage = await reopened.get_session_usage(sid)
    assert (usage.call_count, usage.total_tokens, usage.unknown_calls) == (4, 6, 1)


async def test_pause_and_resume_keep_one_turn(tmp_path):
    path = tmp_path / "paused.db"
    store = SqliteStore(path)
    sid = (await store.create_session()).id
    await store.start_turn(sid, "long prompt")
    await store.pause_turn(sid, "budget")

    (paused,) = await store.list_turns(sid)
    assert paused.status == "paused"
    checkpoint = (await store.list_checkpoints(sid))[0]
    assert checkpoint.next_phase == "paused"

    reopened = SqliteStore(path)
    await reopened.resume_history(sid)
    (running,) = await reopened.list_turns(sid)
    assert (running.id, running.status) == (paused.id, "running")

    await reopened.record_assistant_turn(sid, ModelResponse(content="done"))
    (finished,) = await reopened.list_turns(sid)
    assert (finished.id, finished.status) == (paused.id, "completed")
    event_types = [event.event_type for event in await reopened.list_events(sid)]
    assert event_types.count("turn_paused") == 1
    assert event_types.count("turn_resumed") == 1
    assert event_types[-1] == "turn_completed"

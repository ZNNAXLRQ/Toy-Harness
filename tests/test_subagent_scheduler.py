"""调度器发布事件与审批队列必须使用同一个子运行限定调用 ID。"""

from types import SimpleNamespace

from app.common.api.subagent_scheduler import SubagentTask
from app.common.model.runtime import ToolResult
from app.core.subagent.default_subagent_scheduler import (
    ProcessSubagentScheduler,
    ScopedTools,
)
from app.core.subagent.subagent_context import SubagentContext


class _FakeTools:
    approval_tools = frozenset({"write_file"})

    def approve_call(self, call_id: str) -> None:  # pragma: no cover - denied path
        raise AssertionError(f"denied call must not be authorized: {call_id}")

    def approval_decision(self, name: str, arguments: dict) -> str:
        return "approval"

    def execute(self, call_id: str, name: str, arguments: dict) -> ToolResult:  # pragma: no cover
        raise AssertionError(f"denied call must not be dispatched: {call_id}")


class _FakeRunStore:
    def __init__(self) -> None:
        self.updates: list[tuple[str, str]] = []

    def update_run(self, run_id: str, *, status: str, result_json: str | None = None):
        self.updates.append((run_id, status))
        return SimpleNamespace(id=run_id, status=status)


def _subagent_waiting_call_id(*, run_id: str = "child-run", call_id: str = "call-1") -> dict:
    task = SubagentTask(id="task-1", parent_session_id="s-1", parent_call_id="delegate-1",
                        prompt="write", allowed_tools=("write_file",))
    context = SubagentContext(task=task, max_iterations=4)
    tools = ScopedTools(_FakeTools(), ("write_file",), run_id=run_id,
                        workspace=SimpleNamespace(resolve=lambda value: value))
    events: list[tuple[str, dict]] = []
    gate_calls: list[str] = []

    def approval_gate(*, run_id, call_id, tool_name, arguments, description, on_waiting):
        gate_calls.append(call_id)
        on_waiting("approval-child", "pending")
        return {"approved": False, "approval_id": "approval-child",
                "status": "denied", "message": "denied by test"}

    scheduler = ProcessSubagentScheduler(provider_factory=lambda: None, run_store=_FakeRunStore())
    result = scheduler._dispatch(
        task, tools, run_id, SimpleNamespace(id=call_id, name="write_file"),
        {"file_path": "x.txt", "content": "must not be written"}, context,
        lambda kind, payload: events.append((kind, payload)), approval_gate,
    )
    assert result.status == "denied"
    waiting = [payload for kind, payload in events if kind == "subagent_waiting_approval"]
    assert len(waiting) == 1
    assert gate_calls == [f"{run_id}:{call_id}"]
    return waiting[0]


def test_waiting_event_publishes_the_same_scoped_call_id_as_the_approval_gate():
    payload = _subagent_waiting_call_id()
    assert payload["call_id"] == "child-run:call-1"
    assert payload["approval_id"] == "approval-child"
    assert payload["name"] == "write_file"
    assert payload["subagent_run_id"] == "child-run"

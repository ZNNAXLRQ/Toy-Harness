"""默认组合根与异步端口端到端集成测试（A + B + C + D 真实组件全量装配）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.common.api.llm_provider import ModelResponse, ModelToolCall
from app.common.api.state_store import ApprovalDecision, TurnStatus
from app.common.api.subagent_scheduler import SubagentTask
from app.common.api.tool import ToolResult, ToolSpec
from app.common.event.agent_event import AgentEvent
from app.common.event.event_type import EventType
from app.common.exception import ToolError
from app.core.config.container import build_container, build_default_container, default_components
from app.core.config.settings import DatabaseSettings, HarnessSettings, WorkspaceSettings
from app.state.agents.default_agents_md_loader import DefaultAgentsMdLoader
from app.state.context.manager import BudgetedContext
from app.state.persistence.store import SqliteStore
from app.tools.approval import DefaultApprovalService
from app.tools.audit import DefaultAuditService
from app.tools.registry import DefaultToolRegistry, create_async_builtin_registry
from app.web.sse.sse_event_publisher import SseEventPublisher


class _ScriptedProvider:
    provider_name = "scripted"

    def __init__(self, responses: list[ModelResponse]) -> None:
        self._responses = list(responses)
        self.requests = []

    async def complete(self, request) -> ModelResponse:
        self.requests.append(request)
        return self._responses.pop(0)


def _settings_for(tmp_path: Path) -> HarnessSettings:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return HarnessSettings(
        database=DatabaseSettings(path=str(tmp_path / "harness.db")),
        workspace=WorkspaceSettings(path=str(workspace)),
    )


# ---------------------------------------------------------------------------
# 1. 默认组合根真实装配 + 端到端闭环（SQLite + 工具 + 审批 + 审计 + 回滚 + SSE + 子代理）
# ---------------------------------------------------------------------------


def test_build_default_container_assembles_all_real_components(tmp_path: Path) -> None:
    """不打任何 monkeypatch，直接探测并装配 A/B/C/D 全部真实实现。"""
    settings = _settings_for(tmp_path)

    container = build_default_container(settings)

    assert isinstance(container.components.state, SqliteStore)
    assert isinstance(container.components.subagent_run_store, SqliteStore)
    assert isinstance(container.components.context, BudgetedContext)
    assert isinstance(container.components.agents, DefaultAgentsMdLoader)
    assert isinstance(container.components.tools, DefaultToolRegistry)
    assert isinstance(container.components.approval, DefaultApprovalService)
    assert isinstance(container.components.audit, DefaultAuditService)
    assert isinstance(container.components.events, SseEventPublisher)


async def test_default_container_end_to_end_read_approve_write_rollback_sse_and_subagent(
    tmp_path: Path,
) -> None:
    settings = _settings_for(tmp_path)
    workspace = settings.workspace_path()
    (workspace / "AGENTS.md").write_text("Follow workspace conventions.", encoding="utf-8")
    (workspace / "readme.txt").write_text("initial content", encoding="utf-8")

    components = default_components(settings)
    provider = _ScriptedProvider(
        [
            # 第 1 步：只读工具（免审批直接执行）
            ModelResponse(
                content=None,
                tool_calls=[
                    ModelToolCall(
                        id="call_read",
                        name="read_file",
                        arguments=json.dumps({"file_path": "readme.txt"}),
                    )
                ],
                finish_reason="tool_calls",
                tokens=20,
            ),
            # 第 2 步：写工具（触发挂起审批）
            ModelResponse(
                content=None,
                tool_calls=[
                    ModelToolCall(
                        id="call_write",
                        name="write_file",
                        arguments=json.dumps(
                            {"file_path": "readme.txt", "content": "updated content"}
                        ),
                    )
                ],
                finish_reason="tool_calls",
                tokens=30,
            ),
            # 第 3 步：审批恢复写完后给出最终答复
            ModelResponse(content="已更新 readme.txt", finish_reason="stop", tokens=15),
            # 第 4 步（供子代理调用）：读取文件并总结
            ModelResponse(
                content=None,
                tool_calls=[
                    ModelToolCall(
                        id="sub_read",
                        name="read_file",
                        arguments=json.dumps({"file_path": "readme.txt"}),
                    )
                ],
                finish_reason="tool_calls",
                tokens=10,
            ),
            ModelResponse(content="子代理已确认内容", finish_reason="stop", tokens=12),
        ]
    )
    container = build_container(settings, components, provider=provider)
    session = await container.state.create_session(title="integration")

    # 挂接真实 SSE 订阅者收集本会话事件
    received_sse: list[dict[str, str]] = []

    async def collector() -> None:
        async for frame in components.events.subscribe_sse(session.id):
            received_sse.append(frame)

    task = asyncio.create_task(collector())
    await asyncio.sleep(0)  # 让订阅者完成注册

    try:
        # 1) 启动首轮：read_file 自动完成，write_file 挂起等待审批
        waiting = await container.loop.run_turn(session.id, user_content="读取并更新 readme.txt")
        assert waiting.status == TurnStatus.WAITING_APPROVAL
        assert waiting.pending_call_id == "call_write"
        assert waiting.pending_approval_id is not None
        assert (workspace / "readme.txt").read_text(encoding="utf-8") == "initial content"

        # 确认 AGENTS.md 版本与前缀哈希已落 SQLite
        persisted = await container.state.load_session(session.id)
        assert persisted is not None
        assert persisted.agents_md_version
        assert persisted.prefix_hash
        assert "Follow workspace conventions." in provider.requests[0].prefix[0]["content"]

        # 2) 通过真实 DefaultApprovalService 批准（同事务写审计）
        pending = await components.approval.pending(session.id)
        assert len(pending) == 1 and pending[0].id == waiting.pending_approval_id
        decided = await components.approval.decide(
            waiting.pending_approval_id, ApprovalDecision.APPROVED, actor="reviewer"
        )
        assert decided.status == "approved"

        # 3) 恢复执行：真实写入磁盘、落可回滚凭据、完成本轮
        completed = await container.loop.resume_turn(
            session.id, approval_id=waiting.pending_approval_id
        )
        assert completed.status == TurnStatus.COMPLETED
        assert completed.content == "已更新 readme.txt"
        assert (workspace / "readme.txt").read_text(encoding="utf-8") == "updated content"

        # 审计表包含审批决策记录
        audits = await components.audit.query(session_id=session.id, limit=20)
        assert any(row.action == "approval_decided" and row.actor == "reviewer" for row in audits)

        # 4) 从 SQLite 取出真实补偿凭据并执行回滚
        receipt = await container.state.get_receipt("call_write")
        assert receipt is not None
        rollback_result = await container.tools.get("write_file").rollback(receipt)
        assert rollback_result.status == "success"
        assert (workspace / "readme.txt").read_text(encoding="utf-8") == "initial content"

        # 5) 通过真实容器的子代理调度器执行子任务并落 subagent_runs
        sub_result = await container.subagents.spawn(
            SubagentTask(
                id="task-1",
                parent_session_id=session.id,
                parent_call_id="call_parent",
                prompt="读取 readme.txt 并确认内容",
            )
        )
        assert sub_result.status == "success"
        assert sub_result.summary == "子代理已确认内容"
        runs = await components.subagent_run_store.list_runs(session.id)
        assert len(runs) == 1 and runs[0].status == "success"
    finally:
        components.events.close_session(session.id)
        await task

    # 验证 SSE 流包含单调 id 与关键事件类型（sse-starlette 形状）
    assert received_sse
    assert [frame["id"] for frame in received_sse] == [
        str(i) for i in range(1, len(received_sse) + 1)
    ]
    event_names = [frame["event"] for frame in received_sse]
    assert "approval_required" in event_names
    assert "turn_completed" in event_names
    assert "subagent_finished" in event_names
    assert components.events.subscriber_count(session.id) == 0


# ---------------------------------------------------------------------------
# 2. 异步 ToolRegistry / ApprovalService / AuditService / SseEventPublisher 边界测试
# ---------------------------------------------------------------------------


async def test_async_registry_contract_and_error_handling(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hello", encoding="utf-8")
    registry = create_async_builtin_registry(workspace)

    names = [item["function"]["name"] for item in registry.schemas]
    assert names == [
        "read_file",
        "list_files",
        "write_file",
        "execute_command",
        "run_python",
        "search_files",
    ]

    # 参数校验失败折叠为 error，不抛异常
    bad = await registry.execute("c1", "read_file", {"file_path": 123})
    assert bad.status == "error"

    # 未知工具名抛 ToolError
    with pytest.raises(ToolError):
        await registry.execute("c2", "nonexistent_tool", {})

    # 同名重复注册抛 ToolError
    with pytest.raises(ToolError):
        registry.register(registry.get("read_file"))

    # 不可回滚工具调用 rollback 抛 ToolError
    with pytest.raises(ToolError):
        await registry.get("read_file").rollback("dummy-receipt")

    # 非 object schema 拒绝注册
    class _BadSchemaTool:
        spec = ToolSpec(name="bad", description="bad", parameters={"type": "string"})

        async def execute(self, arguments):
            return ToolResult("success", "ok")

        async def rollback(self, receipt):
            raise ToolError("nope")

    with pytest.raises(ToolError):
        registry.register(_BadSchemaTool())


async def test_default_audit_service_with_sqlite_redacts_before_json(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("INTEGRATION_SECRET", 'sec"ret\\val')
    store = SqliteStore(tmp_path / "audit.db", workspace=tmp_path)
    audit = DefaultAuditService(store)
    session = await store.create_session()

    row = await audit.log(
        action="tool_denied",
        actor="tester",
        session_id=session.id,
        detail={"cmd": 'run sec"ret\\val', "ok": False},
    )
    parsed = json.loads(row.detail or "{}")
    assert parsed["cmd"] == "run [REDACTED]"
    assert parsed["ok"] is False

    rows = await audit.query(session_id=session.id, limit=5)
    assert len(rows) == 1 and rows[0].id == row.id


async def test_sse_event_publisher_best_effort_and_backpressure() -> None:
    publisher = SseEventPublisher(max_queue_size=2)
    e1 = AgentEvent(EventType.USER_MESSAGE, session_id="s1", seq=1, payload={"content": "1"})
    e2 = AgentEvent(EventType.USER_MESSAGE, session_id="s1", seq=2, payload={"content": "2"})
    e3 = AgentEvent(EventType.USER_MESSAGE, session_id="s1", seq=3, payload={"content": "3"})

    # 无订阅者时发布为空操作，不报错
    await publisher.publish(e1)

    stream = publisher.subscribe("s1")
    first_waiter = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    assert publisher.subscriber_count("s1") == 1

    await publisher.publish(e1)
    assert (await first_waiter).seq == 1

    # 连续写入超出队列容量（2）时不阻塞、丢弃最旧一条保留最新两条
    await publisher.publish(e1)
    await publisher.publish(e2)
    await publisher.publish(e3)

    got_a = await anext(stream)
    got_b = await anext(stream)
    assert [got_a.seq, got_b.seq] == [2, 3]

    await stream.aclose()
    assert publisher.subscriber_count("s1") == 0

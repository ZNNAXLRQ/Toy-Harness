"""子代理端口：独立上下文、与主会话一致的工具权限、结果汇总回父会话。

三条边界，避免子代理变成「第二个不受控的主循环」：

1. **权限与主会话完全一致且同步**：子代理继承父会话/父轮当前启用的工具与权限策略，
   主会话能调用的工具（含写工具）子代理也能调用；需要审批的调用与主会话走同一条
   审批链路（由父轮审批队列决定，禁止子代理自我批准），目标路径仍必须能规范化到
   工作区内。子代理不能递归委派（工具视图不含 ``delegate_task``，并受 ``max_depth``
   限制——这是结构性限制，不是权限收窄）。
2. **深度限制**：``max_depth`` 防止子代理再生成子代理形成递归炸弹。
3. **独立运行**：并发上限、迭代上限、取消与超时保证任务可结束；用量如实统计。

## 运行记录与恢复

``subagent_runs`` 是运行状态的**唯一记录**。执行前先落 ``running``，结束后更新为
终态；进程崩溃时遗留的 ``running`` 行在恢复时由调度器判为 ``unknown``（与 tool_call
的 UNKNOWN 同构），**不自动重试**——子代理可能已经产生了外部副作用。
``running()`` 的返回必须能从 ``SubagentRunView`` 重建，不能只存在于内存。

## 实现分层

持久化实现（SQLite）由存储层提供；Web 入口只需要「刷新可查、重启清空」的进程内
记录，因此由 ``app.core.subagent.process_run_store.ProcessSubagentRunStore`` 提供同名
同步方法，字段与 ``SubagentRunView`` 一致。调度器语义（工具白名单、深度、并发、
预算）与 ``web-backend-integration`` 保持一致，见 ``app.core.subagent``。
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Mapping, Protocol, Sequence


class SubagentRunStatus(StrEnum):
    """``subagent_runs.status`` 的合法取值。

    - ``running``：已落库、执行中；
    - ``waiting_approval``：子代理发起的敏感工具正在等待父轮审批队列的决定；
    - ``success`` / ``failed`` / ``cancelled``：终态；
    - ``unknown``：进程崩溃遗留的 ``running``，恢复时改判，**不自动重试**。
    """

    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


TERMINAL_SUBAGENT_STATUSES = frozenset(
    {SubagentRunStatus.SUCCESS, SubagentRunStatus.FAILED, SubagentRunStatus.CANCELLED, SubagentRunStatus.UNKNOWN}
)


@dataclass(frozen=True)
class SubagentTask:
    id: str
    parent_session_id: str
    parent_call_id: str
    prompt: str
    allowed_tools: Sequence[str] = ()
    max_iterations: int = 8
    depth: int = 1
    context: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SubagentResult:
    run_id: str
    status: str
    """``success`` / ``failed`` / ``cancelled`` / ``unknown``。"""
    summary: str
    tokens: int = 0
    steps: int = 0
    detail: Mapping[str, Any] | None = None


class SubagentRunView(Protocol):
    """``subagent_runs`` 表的一行（C 的 dataclass 自动满足）。"""

    id: str
    session_id: str
    parent_task_id: str | None
    status: str
    context_json: str | None
    result_json: str | None
    created_at: int


class SubagentRunStore(Protocol):
    """子代理运行的持久化端口（C 实现，A 的 ``SubagentScheduler`` 消费）。

    没有它，调度器只能把运行状态留在内存里：重启后 UI 看不到「有个子代理曾经在跑」，
    也无法判断它是完成、失败还是未知。
    """

    async def save_run(
        self,
        run_id: str,
        session_id: str,
        *,
        parent_task_id: str | None = None,
        status: str = "running",
        context_json: str | None = None,
    ) -> SubagentRunView: ...

    async def update_run(
        self, run_id: str, *, status: str, result_json: str | None = None
    ) -> SubagentRunView: ...

    async def load_run(self, run_id: str) -> SubagentRunView | None: ...

    async def list_runs(self, session_id: str) -> Sequence[SubagentRunView]: ...


class SubagentScheduler(Protocol):
    async def spawn(self, task: SubagentTask) -> SubagentResult:
        """执行一个子任务并等它结束；超并发/深度限制抛 ``SubagentError``。

        实现需要：``LLMProvider``、与父轮同步的工具视图（继承主会话权限）、同一条
        ``ApprovalService`` 审批链路（需要审批的调用必须经父轮审批，禁止自我批准）
        以及 ``SubagentRunStore``（先落运行记录再执行，结束后更新状态）。崩溃遗留的
        ``running`` 由 ``recover_unknown`` 处理。Web 的进程内实现采用后台线程：
        ``start`` 立即返回，``spawn`` 仅作为同步兼容入口。
        """
        ...

    async def running(self, session_id: str) -> Sequence[SubagentRunView]:
        """当前仍在运行（或崩溃后判为 unknown 待确认）的子任务。"""
        ...

    async def cancel(self, run_id: str) -> None:
        """请求取消一个运行。

        语义：正在执行（本进程持有）的 run 会被取消，``spawn`` 以
        ``SubagentResult(status="cancelled")`` **正常返回**（不抛 ``CancelledError``）；
        未终态的遗留 ``running`` 行（非本进程持有）标记为 ``cancelled``；
        已终态的 run 调 ``cancel`` 是空操作；不存在的 run 抛 ``NotFoundError``。
        """
        ...

    async def recover_unknown(self, session_id: str) -> int:
        """把该会话崩溃遗留的 ``running`` 行判为 ``unknown``，返回处理条数。

        实现必须**跳过当前进程里仍在执行的 run**；已终态的行不动；不重试（子代理可能
        已有外部副作用）。D 在启动/重连恢复时对每个 open 会话调用一次即可。
        """
        ...

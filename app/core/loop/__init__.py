"""Agent 主循环：引擎（模型↔工具状态机）+ 默认实现（会话锁/放弃）。

依赖全部通过端口注入，本包不 import ``app.tools`` / ``app.state`` 的具体实现。

同时保留 Web 入口的挂起/审批轮次原语（``app.core.loop.web_turn``）：
Web 运行时是同步模型，轮次引擎需要与父轮审批队列、进程内持久快照协作，
其实现以同名 WebTurnEngine 导出，供 ``app.web`` 使用。
"""

from app.core.loop.agent_loop_engine import LoopConfig, TurnEngine
from app.core.loop.default_agent_loop import DefaultAgentLoop
from app.core.loop.turn_state import TurnProgress

from app.core.loop.approval_store import (
    ApprovalConflict,
    ApprovalNotFound,
    ProcessApproval,
    ProcessApprovalStore,
    ProcessAudit,
)
from app.core.loop.web_turn import TurnConflict, TurnOutcome, WebTurnEngine

__all__ = [
    "DefaultAgentLoop",
    "LoopConfig",
    "TurnEngine",
    "TurnProgress",
    "ApprovalConflict",
    "ApprovalNotFound",
    "ProcessApproval",
    "ProcessApprovalStore",
    "ProcessAudit",
    "TurnConflict",
    "TurnOutcome",
    "WebTurnEngine",
]

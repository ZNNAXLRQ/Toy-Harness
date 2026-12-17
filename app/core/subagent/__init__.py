"""子代理：与主会话一致权限的执行器 + 独立上下文 + 结果回流。

边界：子代理不落主会话的 transcript，只落 ``subagent_runs``；权限与主会话一致——
继承父会话/父轮当前启用的工具（含写工具）；需要审批的调用走父轮审批链路，禁止自我
批准；目标路径必须在工作区内；不能递归委派（工具视图不含 ``delegate_task``，并受
``max_depth`` 限制）。

本包同时导出两种调度实现：
- ``DefaultSubagentScheduler``：异步端口实现（PR3 / main，供容器装配）；
- ``ProcessSubagentScheduler`` + ``ScopedTools``：Web 后台线程实现（供 Web 运行时）。
"""

from app.core.subagent.default_subagent_scheduler import (
    SUBAGENT_FINISHED,
    SUBAGENT_STARTED,
    SUBAGENT_WAITING_APPROVAL,
    DefaultSubagentScheduler,
    ProcessSubagentScheduler,
    ScopedTools,
)
from app.core.subagent.delegation_policy import (
    DEFAULT_ALLOWED_TOOLS,
    DELEGATE_TOOL,
    READ_ONLY_TOOLS,
    WRITE_TOOLS,
    DelegationPolicy,
)
from app.core.subagent.process_run_store import ProcessSubagentRun, ProcessSubagentRunStore
from app.core.subagent.subagent_context import SubagentContext
from app.core.subagent.subagent_result_merger import (
    MAX_OBSERVATION_CHARS,
    merge_subagent_result,
    result_json,
)
from app.core.subagent.workspace_claims import WorkspaceClaims

__all__ = [
    "DEFAULT_ALLOWED_TOOLS",
    "DELEGATE_TOOL",
    "DefaultSubagentScheduler",
    "MAX_OBSERVATION_CHARS",
    "ProcessSubagentRun",
    "ProcessSubagentRunStore",
    "ProcessSubagentScheduler",
    "READ_ONLY_TOOLS",
    "SUBAGENT_FINISHED",
    "SUBAGENT_STARTED",
    "SUBAGENT_WAITING_APPROVAL",
    "ScopedTools",
    "WRITE_TOOLS",
    "WorkspaceClaims",
    "DelegationPolicy",
    "SubagentContext",
    "merge_subagent_result",
    "result_json",
]

"""子代理：受限并发/深度/迭代的执行器 + 独立上下文 + 结果回流。

边界：子代理不落主会话的消息表，只落进程内 ``subagent_runs`` 记录；工具来自父轮本轮
的授权，可委派工具为 ``DELEGATABLE_TOOLS``；敏感工具复用父轮审批，不能自我批准；
同一规范化工作区路径的读写由 ``WorkspaceClaims`` 串行化。Web 进程重启后这些记录清空，
不做跨进程恢复。
"""

from app.core.subagent.default_subagent_scheduler import (
    SUBAGENT_FINISHED,
    SUBAGENT_STARTED,
    SUBAGENT_WAITING_APPROVAL,
    ProcessSubagentScheduler,
    ScopedTools,
)
from app.core.subagent.delegation_policy import (
    DEFAULT_ALLOWED_TOOLS,
    DELEGATABLE_TOOLS,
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
    "DELEGATABLE_TOOLS",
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

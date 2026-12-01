"""子代理：受限并发/深度/预算的执行器 + 独立上下文 + 结果回流。

边界：子代理不落主会话的消息表，只落进程内 ``subagent_runs`` 记录；工具默认只读；
敏感工具在子代理语境下一律拒绝（父会话的审批不能被子代理借用）。Web 进程重启后
这些记录清空，不做跨进程恢复。
"""

from app.core.subagent.default_subagent_scheduler import ProcessSubagentScheduler
from app.core.subagent.delegation_policy import DEFAULT_ALLOWED_TOOLS, READ_ONLY_TOOLS, DelegationPolicy
from app.core.subagent.process_run_store import ProcessSubagentRun, ProcessSubagentRunStore
from app.core.subagent.subagent_context import SubagentContext
from app.core.subagent.subagent_result_merger import (
    MAX_OBSERVATION_CHARS,
    merge_subagent_result,
    result_json,
)

__all__ = [
    "DEFAULT_ALLOWED_TOOLS",
    "MAX_OBSERVATION_CHARS",
    "ProcessSubagentRun",
    "ProcessSubagentRunStore",
    "ProcessSubagentScheduler",
    "READ_ONLY_TOOLS",
    "DelegationPolicy",
    "SubagentContext",
    "merge_subagent_result",
    "result_json",
]

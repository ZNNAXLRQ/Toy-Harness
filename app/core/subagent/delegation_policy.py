"""委派策略：工具权限、深度上限、并发上限、预算与取消/审批超时。

策略是**纯数据 + 校验**，不含 I/O；调度器在执行前后调用它，违规一律抛
``SubagentError``（失败要响亮，而不是让子代理悄悄降级成「什么都能干」）。

边界（权限与主会话一致）：

1. 子代理与主会话拥有**完全一致且同步的权限**：默认 ``allowed_tools=None`` 表示继承
   父会话/父轮当前启用的工具（含写工具）；需要审批的操作与主会话走同一条审批链路
   （由父轮审批队列决定，子代理不能自我批准），目标路径必须能规范化到工作区内。
2. **深度限制**：``depth`` 从 1 开始，超过 ``max_depth`` 直接拒绝，防止递归炸开。
   子代理的工具视图里不包含 ``delegate_task``，避免委派无限递归（结构性限制，
   不是权限收窄——主会话允许的读写/审批类工具子代理同样可用）。
3. **独立运行**：并发上限、迭代上限、取消与审批/汇合超时保证任务可结束；用量
   如实统计。调度器可选的 token 预算默认不启用（Web 入口不设固定 token 中止），
   调用方仍可通过 ``token_budget`` 显式设置上限。
"""

from dataclasses import dataclass
from math import isfinite
from typing import Sequence

from app.common.exception import SubagentError

READ_ONLY_TOOLS = frozenset({"read_file", "list_files"})
WRITE_TOOLS = frozenset({"write_file"})
DELEGATE_TOOL = "delegate_task"
# 默认继承父会话的全部启用工具（None = inherit from caller），与主会话权限一致。
DEFAULT_ALLOWED_TOOLS = None


@dataclass(frozen=True)
class DelegationPolicy:
    allowed_tools: frozenset[str] | None = DEFAULT_ALLOWED_TOOLS
    max_depth: int = 2
    max_concurrency: int = 2
    max_iterations: int = 8
    token_budget: int | None = None
    approval_timeout_seconds: float = 600.0
    join_timeout_seconds: float = 10.0
    claim_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if self.allowed_tools is not None:
            if not self.allowed_tools:
                raise SubagentError("subagent allowed_tools must not be empty")
            if DELEGATE_TOOL in self.allowed_tools:
                raise SubagentError("recursive delegation is not permitted")
        for name in ("max_depth", "max_concurrency", "max_iterations"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.token_budget is not None:
            if (not isinstance(self.token_budget, int) or isinstance(self.token_budget, bool)
                    or self.token_budget < 1):
                raise ValueError("token_budget must be a positive integer or None")
        for name in ("approval_timeout_seconds", "join_timeout_seconds", "claim_timeout_seconds"):
            value = getattr(self, name)
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or not isfinite(float(value)) or value <= 0):
                raise ValueError(f"{name} must be a positive finite number")

    def check_depth(self, depth: int) -> None:
        if depth < 1:
            raise SubagentError("subagent depth must start at 1", detail={"depth": depth})
        if depth > self.max_depth:
            raise SubagentError(
                f"subagent depth {depth} exceeds max_depth {self.max_depth}",
                detail={"depth": depth, "max_depth": self.max_depth},
            )

    def permits(self, name: str) -> bool:
        # None means inherit from the caller, never from the entire registry.
        return name != DELEGATE_TOOL and (self.allowed_tools is None or name in self.allowed_tools)

    def resolve_tools(self, requested: Sequence[str], available: Sequence[str]) -> tuple[str, ...]:
        """把「任务请求的工具」与「策略允许的工具」与「本轮实际可用的工具」求交。

        任务没有显式请求工具时，取「策略允许 ∩ 本轮可用」；显式请求时才要求请求
        的工具必须全部在策略内且在本轮可用（父轮未启用的工具同样不可用）。
        """
        available_set = set(available)
        allowed = {name for name in available_set if self.permits(name)}
        if requested:
            wanted = set(requested)
            forbidden = {name for name in wanted if not self.permits(name)}
            if forbidden:
                raise SubagentError(
                    f"tool(s) not permitted for subagents: {sorted(forbidden)}",
                    detail={"forbidden": sorted(forbidden), "allowed": sorted(allowed)},
                )
            missing = wanted - available_set
            if missing:
                raise SubagentError(
                    f"requested tool(s) are not enabled in this turn: {sorted(missing)}",
                    detail={"missing": sorted(missing), "available": sorted(available_set)},
                )
        else:
            wanted = allowed
            if not wanted:
                raise SubagentError(
                    "no permitted tools are available for this subagent",
                    detail={"allowed": sorted(allowed), "available": sorted(available_set)},
                )
        selected = tuple(name for name in available if name in wanted)
        if not selected:
            raise SubagentError("no permitted tools are available for this subagent")
        return selected

    def iter_limit(self, requested: int) -> int:
        if not isinstance(requested, int) or isinstance(requested, bool) or requested < 1:
            raise ValueError("max_iterations must be a positive integer")
        return min(requested, self.max_iterations)

    def budget_exceeded(self, tokens: int) -> bool:
        """主循环/测试可显式设置 ``token_budget``；None 表示不设固定 token 中止。"""
        return self.token_budget is not None and tokens > self.token_budget

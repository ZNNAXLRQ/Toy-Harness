"""委派策略：工具白名单、深度上限、并发上限、取消/审批超时。

策略是**纯数据 + 校验**，不含 I/O；调度器在执行前后调用它，违规一律抛
``SubagentError``（失败要响亮，而不是让子代理悄悄降级成「什么都能干」）。

边界（Web 入口）：

1. **工具来自父轮本轮的实际授权**：子代理只能使用「父轮本次已启用 ∩ 服务端已开放 ∩
   适合后台执行」的工具（``DELEGATABLE_TOOLS``）。``execute_command`` / ``run_python``
   不在 Web 的开放范围内，``delegate_task`` 也不可再委派（防止递归）。
2. **写入仍走审批**：``write_file`` 可以委派，但子代理没有自我批准通道；它复用父轮的
   审批队列，一次批准只派发一次，拒绝则不派发。目标路径必须能被 ``Workspace.resolve``
   规范化到工作区内，否则直接拒绝。
3. **深度有限**：``depth`` 从 1 开始，超过 ``max_depth`` 直接拒绝。Web 使用
   ``max_depth=1``，并且子代理的工具视图里根本没有 ``delegate_task``，两层都阻断递归。
4. **可结束**：没有固定 token 预算中止（正常长任务可以完成并如实统计用量），但保留
   迭代上限、并发上限、取消与审批/汇合超时。
"""

from dataclasses import dataclass
from math import isfinite
from typing import Sequence

from app.common.exception import SubagentError

READ_ONLY_TOOLS = frozenset({"read_file", "list_files"})
WRITE_TOOLS = frozenset({"write_file"})
DELEGATABLE_TOOLS = READ_ONLY_TOOLS | WRITE_TOOLS
DEFAULT_ALLOWED_TOOLS = READ_ONLY_TOOLS


@dataclass(frozen=True)
class DelegationPolicy:
    allowed_tools: frozenset[str] = DEFAULT_ALLOWED_TOOLS
    max_depth: int = 2
    max_concurrency: int = 2
    max_iterations: int = 8
    approval_timeout_seconds: float = 600.0
    join_timeout_seconds: float = 10.0
    claim_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if not self.allowed_tools:
            raise SubagentError("subagent allowed_tools must not be empty")
        forbidden = set(self.allowed_tools) - DELEGATABLE_TOOLS
        if forbidden:
            raise SubagentError(
                f"tool(s) cannot be delegated to a subagent: {sorted(forbidden)}",
                detail={"forbidden": sorted(forbidden), "delegatable": sorted(DELEGATABLE_TOOLS)},
            )
        for name in ("max_depth", "max_concurrency", "max_iterations"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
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

    def resolve_tools(self, requested: Sequence[str], available: Sequence[str]) -> tuple[str, ...]:
        """把「任务请求的工具」与「策略允许的工具」与「本轮实际可用的工具」求交。

        任务没有显式请求工具时，取「策略允许 ∩ 本轮可用」；显式请求时才要求请求
        的工具必须全部在策略内且在本轮可用（父轮未启用的工具同样不可用）。
        """

        available_set = set(available)
        if requested:
            wanted = set(requested)
            forbidden = wanted - set(self.allowed_tools)
            if forbidden:
                raise SubagentError(
                    f"tool(s) not permitted for subagents: {sorted(forbidden)}",
                    detail={"forbidden": sorted(forbidden), "allowed": sorted(self.allowed_tools)},
                )
            missing = wanted - available_set
            if missing:
                raise SubagentError(
                    f"requested tool(s) are not enabled in this turn: {sorted(missing)}",
                    detail={"missing": sorted(missing), "available": sorted(available_set)},
                )
        else:
            wanted = set(self.allowed_tools) & available_set
            if not wanted:
                raise SubagentError(
                    "no permitted tools are available for this subagent",
                    detail={"allowed": sorted(self.allowed_tools), "available": sorted(available_set)},
                )
        selected = tuple(name for name in available if name in wanted)
        if not selected:
            raise SubagentError("no permitted tools are available for this subagent")
        return selected

    def iter_limit(self, requested: int) -> int:
        if not isinstance(requested, int) or isinstance(requested, bool) or requested < 1:
            raise ValueError("max_iterations must be a positive integer")
        return min(requested, self.max_iterations)

# 来源：D:/Programs/Python/OOAD/Assignment1/support/runtime.py:confirm_action（17–37 行）。
# 功能：保留显式批准和默认拒绝，将终端输入移到可注入适配器，不让工具直接 input；
#       同时提供实现 common/api/approval_service.py 端口的 DefaultApprovalService（委托 StateStore）。
from typing import Any, Mapping, Sequence

from app.common.api.state_store import (
    ApprovalDecision,
    ApprovalView,
    StateStore,
    ToolCallView,
)
from app.common.security import redact

READ_ONLY_TOOLS = frozenset({"read_file", "list_files", "search_files"})


class DenyApproval:
    def approve(self, request):
        return False


class TerminalApproval:
    def approve(self, request):
        print(redact(f"[APPROVAL] {request.call_id} {request.description}"), flush=True)
        try:
            answer = input("Allow this operation? [y/N]: ")
        except (EOFError, KeyboardInterrupt):
            return False
        return answer.strip().lower() in {"y", "yes"}


class DefaultApprovalService:
    """实现 ``app.common.api.approval_service.ApprovalService`` 端口。

    策略为纯函数（只读工具免审批，其余全部需要宿主确认）；挂起与决策写入全部
    委托给 ``StateStore``，以保持与 ``tool_calls`` / ``audit_logs`` 同事务原子性。
    """

    def __init__(
        self,
        store: StateStore,
        *,
        read_only_tools: frozenset[str] = READ_ONLY_TOOLS,
    ) -> None:
        self.store = store
        self._read_only_tools = frozenset(read_only_tools)

    def requires_approval(self, tool_name: str, arguments: Mapping[str, Any]) -> bool:
        del arguments
        return tool_name not in self._read_only_tools

    async def request(self, call: ToolCallView) -> ApprovalView:
        return await self.store.record_approval_request(
            call.session_id,
            call.id,
            call.tool_name,
            call.arguments,
            f"Approve {call.tool_name}",
        )

    async def decide(
        self, approval_id: str, decision: ApprovalDecision, *, actor: str
    ) -> ApprovalView:
        return await self.store.decide_approval(approval_id, decision, actor=actor)

    async def pending(self, session_id: str | None = None) -> Sequence[ApprovalView]:
        return await self.store.list_pending_approvals(session_id)

    async def find_for_call(self, call_id: str) -> ApprovalView | None:
        return await self.store.get_approval_for_call(call_id)


__all__ = [
    "DefaultApprovalService",
    "DenyApproval",
    "READ_ONLY_TOOLS",
    "TerminalApproval",
]

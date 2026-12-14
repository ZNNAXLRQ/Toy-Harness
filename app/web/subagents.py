"""Web 子代理接线：委派工具、后台运行记录与公开投影。

与 ``web-approval`` 阶段的边界保持一致：

- 委派只能发生在父轮里（模型调用 ``delegate_task``），没有单独的写入口；
- 子代理工具集 = 父轮本轮已启用的服务端工具 ∩ 可委派工具（读工具 + ``write_file``），
  ``delegate_task`` 本身不会进入子代理，``execute_command`` / ``run_python`` 不在
  Web 的开放范围内；
- ``write_file`` 可以委派，但复用父轮的审批队列：一次批准只派发一次，拒绝不派发；
  取消或审批超时把待审批记录原子地转为 ``cancelled`` / ``expired`` 并写审计，之后
  迟到的决定返回 409，写入不会派发；
- 运行记录保存在当前 Web 进程（``ProcessSubagentRunStore``），刷新可查，
  服务重启后清空，不写 SQLite，也没有跨进程恢复；
- 查询返回的是脱敏后的只读投影，不含子代理 transcript、工具参数或工具输出；
- ``delegate_task`` 立即返回，子代理在后台线程执行；父轮在后续模型请求前汇合已完成
  的结果，并在收尾时做有界等待（``waiting_approval`` 不会阻塞父轮返回）；若结果恰好
  在父模型生成答案期间完成，收尾汇合后会再用剩余迭代预算请求一次父模型，使最终回答
  包含该结果，且已派发的调用不会重复。
"""

import json
import time
from threading import RLock
from typing import Any, Callable, Iterable, Sequence
from uuid import uuid4

from app.common.api.subagent_scheduler import SubagentResult, SubagentTask
from app.common.exception import NotFoundError, SubagentError
from app.common.model.runtime import ToolResult
from app.core.loop.approval_store import (
    APPROVED,
    CANCELLED,
    DENIED,
    EXPIRED,
    ApprovalConflict,
    ApprovalNotFound,
    ProcessApprovalStore,
)
from app.core.subagent import (
    DELEGATABLE_TOOLS,
    ProcessSubagentRun,
    ProcessSubagentRunStore,
    ProcessSubagentScheduler,
    DelegationPolicy,
    WorkspaceClaims,
    merge_subagent_result,
)
from app.web.redaction import public_text

DELEGATE_TOOL = "delegate_task"
DELEGATION_DEPTH = 1
MAX_PROMPT_CHARS = 2000

DELEGATE_SCHEMA = {
    "type": "function",
    "function": {
        "name": DELEGATE_TOOL,
        "description": (
            "Delegate an independently verifiable subtask to a background subagent with its own "
            "context and iteration limit. The subagent only receives the tools enabled in this "
            "turn that are safe for background work (read_file, list_files and write_file). "
            "write_file still needs host approval, the subagent cannot delegate further, and "
            "independent subtasks may run concurrently. Do not delegate work the main turn needs "
            "immediately, dependent steps, or the same subtask twice."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Subtask instruction for the subagent"},
                "tools": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": (
                        "Optional subset of this turn's readable/writable tools; write_file "
                        "still requires approval"
                    ),
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
}

WEB_DELEGATION_POLICY = DelegationPolicy(
    allowed_tools=DELEGATABLE_TOOLS,
    max_depth=1,
    max_concurrency=2,
    max_iterations=6,
    approval_timeout_seconds=600.0,
    join_timeout_seconds=10.0,
)


def _denied(message: str) -> ToolResult:
    return ToolResult("denied", message, False)


def _error(message: str) -> ToolResult:
    return ToolResult("error", message)


class _UsageRecordingProvider:
    """Wrap a background provider so each model call persists measured usage."""

    def __init__(self, provider, usage, *, session_id: str, run_id: str) -> None:
        self._provider = provider
        self._usage = usage
        self._session_id = session_id
        self._run_id = run_id

    def complete(self, messages, tools):
        model = getattr(self._provider, "model", None)
        call_id = None
        try:
            call_id = self._usage.begin_model(
                self._session_id, type(self._provider).__name__, model,
                run_id=self._run_id)
            response = self._provider.complete(messages, tools)
        except Exception:
            if call_id is not None:
                try:
                    self._usage.finish_model(call_id, None, "failed")
                except Exception:  # noqa: BLE001 - keep the provider error
                    pass
            raise
        self._usage.finish_model(call_id, response, None)
        return response

    def close(self):
        close = getattr(self._provider, "close", None)
        if callable(close):
            close()


class SubagentService:
    """Owns the run store, background scheduler and approval bridge."""

    def __init__(
        self,
        provider_factory: Callable[[], Any],
        *,
        approvals: ProcessApprovalStore,
        policy: DelegationPolicy | None = None,
        claims: WorkspaceClaims | None = None,
        run_store=None,
        usage=None,
        audit_sink: Callable[..., Any] | None = None,
    ) -> None:
        self.policy = policy or WEB_DELEGATION_POLICY
        self.approvals = approvals
        self.store = run_store if run_store is not None else ProcessSubagentRunStore()
        self.usage = usage
        self.audit_sink = audit_sink
        self.scheduler = ProcessSubagentScheduler(
            provider_factory=provider_factory,
            run_store=self.store,
            policy=self.policy,
            claims=claims,
        )
        self._lock = RLock()
        self._finished: dict[str, list[str]] = {}
        # Approvals currently being waited on, per subagent run.  Cancelling a
        # run closes them atomically so a late human decision cannot win.
        self._pending_approvals: dict[str, set[str]] = {}

    # --- delegation ----------------------------------------------------

    def delegate(
        self,
        *,
        session_id: str,
        parent_run_id: str,
        parent_call_id: str,
        arguments: dict[str, Any],
        tools,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        provider_factory: Callable[[], Any] | None = None,
    ) -> ToolResult:
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt.strip()) > MAX_PROMPT_CHARS:
            return _error(f"Subagent prompt must be 1-{MAX_PROMPT_CHARS} characters.")
        requested = arguments.get("tools")
        if requested is not None and (not isinstance(requested, list)
                                      or not all(isinstance(item, str) and item for item in requested)):
            return _error("Subagent tools must be a list of tool names.")

        available = sorted(set(tools.enabled) & DELEGATABLE_TOOLS)
        try:
            allowed = self.policy.resolve_tools(requested or (), available)
        except SubagentError as error:
            detail = error.detail or {}
            if "forbidden" in detail or "missing" in detail:
                # A request for a tool outside the parent's enabled set is refused
                # before any run record is written; nothing is dispatched.
                return _denied("Subagent can only use tools enabled in this turn.")
            return _error("No delegatable tools are enabled for this subagent.")

        task = SubagentTask(
            id=uuid4().hex,
            parent_session_id=session_id,
            parent_call_id=parent_call_id,
            prompt=prompt.strip(),
            allowed_tools=allowed,
            max_iterations=self.policy.max_iterations,
            depth=DELEGATION_DEPTH,
            context={"parent_run_id": parent_run_id},
        )
        relay = self._relay(parent_run_id, on_event)
        raw_factory = provider_factory or self.provider_factory
        run_id = task.id

        def recording_factory():
            provider = raw_factory()
            if self.usage is None:
                return provider
            return _UsageRecordingProvider(provider, self.usage,
                                           session_id=session_id, run_id=run_id)

        try:
            row = self.scheduler.start(
                task,
                tools,
                on_event=relay,
                approval_gate=self._approval_gate(session_id),
                provider_factory=recording_factory,
            )
        except SubagentError as error:
            return _error(f"Subagent could not start: {error}")
        return ToolResult("success", {
            "subagent_run_id": row.id,
            "status": row.status,
            "allowed_tools": list(row.allowed_tools),
            "message": (
                "Subagent started in the background. Its result will be merged into "
                "this turn when it is ready; writes still wait for host approval."
            ),
        })

    # --- result merging ------------------------------------------------

    def _relay(self, parent_run_id: str,
               on_event: Callable[[str, dict[str, Any]], None] | None):
        def relay(kind: str, payload: dict[str, Any]) -> None:
            if kind == "subagent_finished":
                result = SubagentResult(
                    run_id=str(payload.get("subagent_run_id") or ""),
                    status=str(payload.get("status") or "failed"),
                    summary=str(payload.get("summary") or ""),
                    tokens=payload.get("tokens", 0) if isinstance(payload.get("tokens", 0), int) else 0,
                    steps=payload.get("steps", 0) if isinstance(payload.get("steps", 0), int) else 0,
                )
                observation = merge_subagent_result(result)
                with self._lock:
                    self._finished.setdefault(parent_run_id, []).append(observation)
            if on_event is not None:
                on_event(kind, payload)
        return relay

    def take_finished(self, parent_run_id: str) -> list[str]:
        with self._lock:
            return self._finished.pop(parent_run_id, [])

    def wait_for_parent(self, parent_run_id: str, timeout: float | None = None) -> None:
        self.scheduler.wait_for_parent(parent_run_id,
                                       self.policy.join_timeout_seconds if timeout is None else timeout)


    # --- approvals -----------------------------------------------------

    def _close_pending(self, run_id: str, status: str, reason: str) -> None:
        """Atomically close every approval this run is still waiting on."""

        with self._lock:
            approval_ids = list(self._pending_approvals.get(run_id, ()))
        for approval_id in approval_ids:
            prior = self.approvals.get(approval_id)
            if prior is None or prior.status != "pending":
                continue
            try:
                row = self.approvals.close(approval_id, status=status, actor="system",
                                           reason=reason)
            except (ApprovalConflict, ApprovalNotFound):
                # A human decision or another close already won; never retry.
                continue
            self._mirror_close(row, reason)

    def _mirror_close(self, row, reason: str | None) -> None:
        if self.audit_sink is None or row is None:
            return
        try:
            self.audit_sink(
                action=f"approval_{row.status}", actor=row.decided_by or "system",
                session_id=row.session_id,
                detail={"approval_id": row.id, "call_id": row.call_id,
                        "tool_name": row.tool_name, "decision": row.status,
                        "reason": reason})
        except Exception:  # noqa: BLE001 - the closure already won
            pass

    def _approval_gate(self, session_id: str):
        def settle(approval_id: str, status: str, reason: str):
            """Move a pending row to a terminal non-decision state (atomic)."""

            prior = self.approvals.get(approval_id)
            if prior is None:
                return None
            if prior.status == status:
                return prior
            if prior.status != "pending":
                return prior
            try:
                row = self.approvals.close(approval_id, status=status,
                                           actor="system", reason=reason)
            except (ApprovalConflict, ApprovalNotFound):
                return self.approvals.get(approval_id)
            self._mirror_close(row, reason)
            return row

        def gate(*, run_id: str, call_id: str, tool_name: str, arguments: dict[str, Any],
                 description: str, on_waiting: Callable[[str, str], None]) -> dict[str, Any]:
            approval = self.approvals.request(
                session_id=session_id,
                run_id=run_id,
                call_id=call_id,
                tool_name=tool_name,
                arguments=json.dumps(arguments, ensure_ascii=False),
                description=description,
            )
            with self._lock:
                self._pending_approvals.setdefault(run_id, set()).add(approval.id)
            try:
                on_waiting(approval.id, "pending")
                deadline = time.monotonic() + self.policy.approval_timeout_seconds
                while time.monotonic() < deadline:
                    if self.scheduler.is_cancelled(run_id):
                        # Cancellation always wins: close the queue entry so a
                        # late approve/deny cannot dispatch anything.
                        settle(approval.id, CANCELLED, "subagent run was cancelled")
                        return {"approved": False, "approval_id": approval.id,
                                "status": CANCELLED,
                                "message": "Subagent cancelled while waiting for approval."}
                    row = self.approvals.get(approval.id)
                    if row is None:
                        return {"approved": False, "approval_id": approval.id, "status": DENIED,
                                "message": "Approval record disappeared; nothing was dispatched."}
                    if row.status == APPROVED:
                        return {"approved": True, "approval_id": approval.id, "status": APPROVED}
                    if row.status == DENIED:
                        return {"approved": False, "approval_id": approval.id, "status": DENIED,
                                "message": "Subagent operation denied by the approver."}
                    if row.status in {EXPIRED, CANCELLED}:
                        return {"approved": False, "approval_id": approval.id,
                                "status": row.status,
                                "message": "Subagent approval is no longer pending; "
                                           "nothing was dispatched."}
                    time.sleep(0.01)
                closed = settle(approval.id, EXPIRED, "subagent approval timed out")
                if closed is not None and closed.status == APPROVED:
                    # The approver won the race by a few milliseconds; that
                    # decision is already terminal and may dispatch exactly once.
                    return {"approved": True, "approval_id": approval.id, "status": APPROVED}
                if closed is not None and closed.status == DENIED:
                    return {"approved": False, "approval_id": approval.id, "status": DENIED,
                            "message": "Subagent operation denied by the approver."}
                # A concurrent cancellation may have closed the row first; report
                # the actual terminal state instead of a stale ``expired``.
                return {"approved": False, "approval_id": approval.id,
                        "status": closed.status if closed is not None else EXPIRED,
                        "message": "Subagent approval timed out; nothing was dispatched."}
            finally:
                with self._lock:
                    ids = self._pending_approvals.get(run_id)
                    if ids is not None:
                        ids.discard(approval.id)
                        if not ids:
                            self._pending_approvals.pop(run_id, None)
        return gate

    # --- queries -------------------------------------------------------

    def list_rows(self, session_id: str | None = None, *,
                  parent_run_id: str | None = None) -> list[ProcessSubagentRun]:
        if session_id is not None:
            rows: Iterable[ProcessSubagentRun] = self.store.list_runs(session_id)
            if parent_run_id is not None:
                rows = [row for row in rows if row.parent_run_id == parent_run_id]
        elif parent_run_id is not None:
            rows = self.store.list_for_parent(parent_run_id)
        else:
            rows = self.store.list_runs(None)
        return sorted(rows, key=lambda row: (row.created_at, row.id))

    def get_row(self, run_id: str) -> ProcessSubagentRun | None:
        return self.store.load_run(run_id)

    def running(self, session_id: str) -> Sequence[ProcessSubagentRun]:
        return self.scheduler.running(session_id)

    def cancel(self, run_id: str) -> ProcessSubagentRun:
        # Set the cancellation flag first so the worker stops at the next
        # checkpoint, then atomically close any approval it is still waiting on.
        # The close runs in ``finally``: even a refused or unknown cancellation
        # must not leave a pending row that a late human decision could approve.
        try:
            self.scheduler.cancel(run_id)
        finally:
            self._close_pending(run_id, CANCELLED, "subagent run was cancelled")
        row = self.store.load_run(run_id)
        if row is None:
            raise NotFoundError(f"subagent run {run_id} not found")
        return row


def public_subagent(run: ProcessSubagentRun, private_values: Sequence[str] = ()) -> dict[str, Any]:
    """Project one run without transcript, tool arguments or tool output."""

    result = run.result
    detail = result.get("detail") if isinstance(result.get("detail"), dict) else {}
    tool_rows = detail.get("tools") if isinstance(detail.get("tools"), list) else []
    approval = detail.get("approval") if isinstance(detail.get("approval"), dict) else {}
    approval_status = approval.get("status")
    return {
        "id": run.id,
        "session_id": run.session_id,
        "parent_run_id": public_text(run.parent_run_id, private_values) if run.parent_run_id else None,
        "parent_call_id": public_text(run.parent_task_id, private_values) if run.parent_task_id else None,
        "status": run.status,
        "prompt": public_text(run.prompt, private_values),
        "allowed_tools": list(run.allowed_tools),
        "depth": run.depth,
        "summary": public_text(result.get("summary") or "", private_values),
        "tokens": result.get("tokens", 0) if isinstance(result.get("tokens", 0), int) else 0,
        "steps": result.get("steps", 0) if isinstance(result.get("steps", 0), int) else 0,
        "approval_id": approval.get("id"),
        "approval_status": approval_status if isinstance(approval_status, str) else None,
        "tools": [
            {"name": public_text(str(item.get("name", "")), private_values),
             "status": str(item.get("status", ""))}
            for item in tool_rows if isinstance(item, dict)
        ],
        "created_at": run.created_at,
        "updated_at": run.updated_at,
    }


__all__ = [
    "DELEGATE_SCHEMA",
    "DELEGATE_TOOL",
    "DELEGATION_DEPTH",
    "MAX_PROMPT_CHARS",
    "SubagentService",
    "WEB_DELEGATION_POLICY",
    "public_subagent",
]


"""Web 子代理接线：委派工具、进程内运行记录与公开投影。

与 ``web-approval`` 阶段的边界保持一致：

- 委派只能发生在父轮里（模型调用 ``delegate_task``），没有单独的写入口；
- 子代理工具集 = 父轮本轮已启用的服务端只读工具 ∩ 委派策略白名单，
  因此写工具、审批工具和 ``delegate_task`` 本身都不会进入子代理；
- 运行记录保存在当前 Web 进程（``ProcessSubagentRunStore``），刷新可查，
  服务重启后清空，不写 SQLite，也没有跨进程恢复；
- 查询返回的是脱敏后的只读投影，不含子代理 transcript、工具参数或工具输出。
"""

import json
from typing import Any, Callable, Iterable, Sequence
from uuid import uuid4

from app.common.api.subagent_scheduler import SubagentTask
from app.common.exception import SubagentError
from app.common.model.runtime import ToolResult
from app.core.subagent import (
    ProcessSubagentRun,
    ProcessSubagentRunStore,
    ProcessSubagentScheduler,
    READ_ONLY_TOOLS,
    DelegationPolicy,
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
            "Delegate a read-only subtask to a subagent with an independent context, "
            "budget and iteration limit. The subagent only receives the read-only tools "
            "enabled in this turn and cannot delegate further or modify anything."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Subtask instruction for the subagent"},
                "tools": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "Optional subset of the read-only tools enabled in this turn",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
}

WEB_DELEGATION_POLICY = DelegationPolicy(
    allowed_tools=READ_ONLY_TOOLS,
    max_depth=1,
    max_concurrency=2,
    max_iterations=4,
    token_budget=4000,
)


def _denied(message: str) -> ToolResult:
    return ToolResult("denied", message, False)


def _error(message: str) -> ToolResult:
    return ToolResult("error", message)


class SubagentService:
    """Owns the process-local run store and the synchronous scheduler."""

    def __init__(self, provider_factory: Callable[[], Any], *, policy: DelegationPolicy | None = None) -> None:
        self.policy = policy or WEB_DELEGATION_POLICY
        self.store = ProcessSubagentRunStore()
        self.scheduler = ProcessSubagentScheduler(
            provider_factory=provider_factory,
            run_store=self.store,
            policy=self.policy,
        )

    def delegate(
        self,
        *,
        session_id: str,
        parent_run_id: str,
        parent_call_id: str,
        arguments: dict[str, Any],
        tools,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> ToolResult:
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt.strip()) > MAX_PROMPT_CHARS:
            return _error(f"Subagent prompt must be 1-{MAX_PROMPT_CHARS} characters.")
        requested = arguments.get("tools")
        if requested is not None and (not isinstance(requested, list)
                                      or not all(isinstance(item, str) and item for item in requested)):
            return _error("Subagent tools must be a list of tool names.")

        available = sorted(tools.enabled & READ_ONLY_TOOLS)
        try:
            allowed = self.policy.resolve_tools(requested or (), available)
        except SubagentError as error:
            detail = error.detail or {}
            if "forbidden" in detail or "missing" in detail:
                # A request for a tool outside the parent's enabled read-only set is
                # refused before any run record is written; nothing is dispatched.
                return _denied("Subagent can only use read-only tools enabled in this turn.")
            return _error("No read-only tools are enabled for this subagent.")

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
        result = self.scheduler.spawn(task, tools, on_event=on_event)
        observation = json.loads(merge_subagent_result(result))
        return ToolResult("success" if result.status == "success" else "error", observation)

    # --- queries -----------------------------------------------------

    def list_rows(self, session_id: str | None = None, *,
                  parent_run_id: str | None = None) -> list[ProcessSubagentRun]:
        rows: Iterable[ProcessSubagentRun] = (self.store.list_for_parent(parent_run_id)
                                              if parent_run_id is not None else self.store.list_runs(session_id))
        if session_id is not None:
            rows = [row for row in rows if row.session_id == session_id]
        return sorted(rows, key=lambda row: (row.created_at, row.id))

    def get_row(self, run_id: str) -> ProcessSubagentRun | None:
        return self.store.load_run(run_id)

    def running(self, session_id: str) -> Sequence[ProcessSubagentRun]:
        return self.scheduler.running(session_id)


def public_subagent(run: ProcessSubagentRun, private_values: Sequence[str] = ()) -> dict[str, Any]:
    """Project one run without transcript, tool arguments or tool output."""

    result = run.result
    detail = result.get("detail") if isinstance(result.get("detail"), dict) else {}
    tool_rows = detail.get("tools") if isinstance(detail.get("tools"), list) else []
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

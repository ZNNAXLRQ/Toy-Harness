"""Parallel, read-only contributions for the Web team mode."""

import asyncio
import json
from typing import Awaitable, Callable
from uuid import uuid4

from app.common.model.runtime import ModelResponse, ToolCall


_ROLES = (
    ("planner", "提取任务目标，为主 Agent 列出一到三步执行建议。"),
    ("reviewer", "复核任务要求，列出应核对的边界、限制和验收条件。"),
)
_SUMMARY_LIMIT = 500
_MAX_ROUNDS = 4


async def gather_contributions(
    prompt: str,
    provider: str,
    *,
    complete: Callable[[list[dict], list[dict]], Awaitable[ModelResponse]],
    emit: Callable[..., Awaitable[object]],
    read_tools: list[dict],
    execute_read: Callable[[str, ToolCall], Awaitable[dict]],
) -> tuple[list[str], int]:
    """Gather independent read-only contributions and model usage."""

    async def contribute(task_id: str, role_prompt: str) -> tuple[str | None, int]:
        run_id = uuid4().hex
        await emit("subagent_started", run_id=run_id, task_id=task_id)

        if provider == "demo":
            await asyncio.sleep(0.8)
            summary = ("目标已拆解为可执行步骤，先明确输入和预期结果。" if task_id == "planner"
                       else "需检查输入边界、失败分支和结果是否符合预期。")
            tokens = 0
        else:
            tokens = 0
            try:
                messages = [{"role": "system", "content": (
                    f"{role_prompt} 你是主 Agent 的只读顾问。可以使用只读工具检查任务涉及的文件。"
                    "需要修改时，仅给出建议，由主 Agent 执行。不要模拟调用，也不要请求写入权限。"
                )}, {"role": "user", "content": f"请为主 Agent 评估以下任务：\n{prompt}"}]
                summary = ""
                seen = set()
                for _ in range(_MAX_ROUNDS):
                    response = await complete(messages, read_tools)
                    tokens += response.tokens
                    if response.finish_reason in {"length", "content_filter"}:
                        break
                    if not response.tool_calls:
                        summary = (response.content or "").strip()[:_SUMMARY_LIMIT]
                        break
                    calls = response.tool_calls
                    ids = {call.id for call in calls}
                    if not all(ids) or len(ids) != len(calls) or ids & seen or len(calls) > 4:
                        raise ValueError("Invalid adviser tool calls")
                    seen.update(ids)
                    assistant = {"role": "assistant", "content": response.content,
                                 "tool_calls": [call.to_message() for call in calls]}
                    if response.reasoning_content is not None:
                        assistant["reasoning_content"] = response.reasoning_content
                    messages.append(assistant)
                    for call in calls:
                        observation = await execute_read(run_id, call)
                        messages.append({
                            "role": "tool", "tool_call_id": call.id,
                            "content": json.dumps(observation, ensure_ascii=False),
                        })
            except asyncio.CancelledError:
                raise
            except Exception:
                await emit("subagent_finished", run_id=run_id, status="failed",
                           summary="贡献生成失败。", tokens=tokens)
                return None, tokens

        if not summary:
            await emit("subagent_finished", run_id=run_id, status="failed",
                       summary="未返回可用摘要。", tokens=tokens)
            return None, tokens

        await emit("subagent_finished", run_id=run_id, status="completed",
                   summary=summary, tokens=tokens)
        label = "计划" if task_id == "planner" else "复核"
        return f"[{label}] {summary}", tokens

    results = await asyncio.gather(*(contribute(task_id, role) for task_id, role in _ROLES))
    return [summary for summary, _ in results if summary is not None], sum(tokens for _, tokens in results)

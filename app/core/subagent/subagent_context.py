"""子代理的独立上下文。

子代理**不写主会话**：它的消息列表只存在内存里（``subagent_runs`` 只记录 brief 与
结果，完整 transcript 不落库）。因此这里是一个纯粹的对话容器，不做持久化、
不做摘要（预算内由迭代上限约束）。

它在进程内的生命周期 = 一次后台运行／一次 ``spawn``；父会话的 ``messages`` /
``tool_calls`` 不会被它改写，这是「独立上下文」的硬要求。

兼容两种模型/工具结果形状（PR2 的 ``app.common.api`` 端口类型与旧
``app.common.model.runtime`` 类型），两个子代理调度器共用本容器。
"""

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass
class SubagentContext:
    task: Any
    max_iterations: int
    token_budget: int | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    tokens: int = 0
    steps: int = 0
    tool_statuses: list[dict[str, str]] = field(default_factory=list)
    approval_id: str | None = None
    approval_status: str | None = None

    def __post_init__(self) -> None:
        self.messages.append({"role": "user", "content": self.task.prompt})

    def to_wire(self) -> list[dict[str, Any]]:
        return list(self.messages)

    def add_model_response(self, response: Any) -> None:
        """记录一次模型响应；``reasoning_content`` 不放进 wire（跨供应商不安全）。"""
        self.steps += 1
        self.tokens += getattr(response, "tokens", 0) or 0
        message: dict[str, Any] = {"role": "assistant", "content": response.content}
        if response.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in response.tool_calls
            ]
        self.messages.append(message)

    def add_tool_result(self, call_id: str, name: Any = "", result: Any = None) -> None:
        """兼容 ``(call_id, result)`` 与 ``(call_id, name, result)`` 两种调用方式。"""
        if result is None:
            result = name
            name = ""
        content = (result.to_content() if hasattr(result, "to_content")
                   else json.dumps(result.to_dict(), ensure_ascii=False))
        self.messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": content,
        })
        # 只记录工具名与状态，供结果取证；不记录参数或输出，避免把文件正文带进运行记录。
        self.tool_statuses.append({"name": str(name), "status": str(result.status)})

    @property
    def last_content(self) -> str | None:
        for message in reversed(self.messages):
            if message.get("role") == "assistant" and message.get("content"):
                return message["content"]
        return None

    def budget_exceeded(self) -> bool:
        return self.token_budget is not None and self.tokens > self.token_budget

    def iteration_exhausted(self) -> bool:
        return self.steps >= self.max_iterations

"""基于进程内 asyncio.Queue 的 SSE 事件发布器（实现 ``EventPublisher`` 端口）。

遵循事件端口契约：
- **best-effort**：没有订阅者时 ``publish`` 为空操作；慢订阅者队列满时丢弃最旧事件，
  永不阻塞或抛错拖垮主循环；
- **SSE 帧序列化**：事件对象自带 ``AgentEvent.to_sse()``（构造期已完成 payload 校验与
  脱敏）；每个订阅连接维护独立单调递增值作为 SSE ``id:``，不把 ``event.seq``（消息锚点）
  直接当作事件唯一 ID。
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import AsyncIterator

from app.common.event.agent_event import AgentEvent


class SseEventPublisher:
    """实现 ``app.common.event.event_publisher.EventPublisher`` 端口。"""

    def __init__(self, *, max_queue_size: int = 256) -> None:
        if isinstance(max_queue_size, bool) or not isinstance(max_queue_size, int) or max_queue_size < 1:
            raise ValueError("max_queue_size must be a positive integer")
        self._max_queue_size = max_queue_size
        self._subscribers: dict[str, set[asyncio.Queue[AgentEvent | None]]] = defaultdict(set)

    async def publish(self, event: AgentEvent) -> None:
        """向同一会话的所有活跃订阅者推送事件；无订阅者时为空操作。"""
        queues = list(self._subscribers.get(event.session_id, ()))
        for queue in queues:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # 极端并发下仍坚持 best-effort，不拖垮调用方。
                pass

    async def subscribe(self, session_id: str) -> AsyncIterator[AgentEvent]:
        """订阅某会话的事件流，直到会话关闭或调用方退出迭代。"""
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers[session_id].add(queue)
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield event
        finally:
            bucket = self._subscribers.get(session_id)
            if bucket is not None:
                bucket.discard(queue)
                if not bucket:
                    self._subscribers.pop(session_id, None)

    async def subscribe_sse(self, session_id: str) -> AsyncIterator[dict[str, str]]:
        """订阅并直接产出 ``sse-starlette`` 形状的字典（附独立单调事件 id）。"""
        event_id = 0
        async for event in self.subscribe(session_id):
            event_id += 1
            yield {"id": str(event_id), **event.to_sse()}

    def close_session(self, session_id: str) -> None:
        """优雅结束某会话下所有活跃订阅流。"""
        for queue in list(self._subscribers.get(session_id, ())):
            self._enqueue_sentinel(queue)

    def close(self) -> None:
        """优雅结束全部订阅流。"""
        for session_id in list(self._subscribers):
            self.close_session(session_id)

    def subscriber_count(self, session_id: str | None = None) -> int:
        if session_id is not None:
            return len(self._subscribers.get(session_id, ()))
        return sum(len(bucket) for bucket in self._subscribers.values())

    @staticmethod
    def _enqueue_sentinel(queue: asyncio.Queue[AgentEvent | None]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            pass


__all__ = ["SseEventPublisher"]

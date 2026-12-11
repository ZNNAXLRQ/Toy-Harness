"""Best-effort live notifications. Durable SSE uses the SQLite cursor in app.web.history."""

import asyncio
from collections import defaultdict


class SseEventPublisher:
    def __init__(self):
        self._subscribers = defaultdict(set)

    async def publish(self, event):
        for queue in self._subscribers.get(event.session_id, ()):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)

    async def subscribe(self, session_id):
        queue = asyncio.Queue(maxsize=128)
        subscribers = self._subscribers[session_id]
        subscribers.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            subscribers.remove(queue)
            if not subscribers:
                del self._subscribers[session_id]

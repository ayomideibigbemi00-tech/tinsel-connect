"""In-process event bus that fans hub events out to connected client apps."""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any


class EventBus:
    def __init__(self, max_queue: int = 500):
        self._subscribers: set[asyncio.Queue] = set()
        self.max_queue = max_queue

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(self.max_queue)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, /, **data: Any) -> None:
        event = {**data, "type": event_type, "ts": time.time()}
        for q in list(self._subscribers):
            if q.full():  # a stalled client must not block the hub; drop its oldest event
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(event)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

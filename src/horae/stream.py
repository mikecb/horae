"""The event stream: tells connected clients that something changed.

Events are small notices (what changed, and its id), not the changed records.
A client reacts by fetching what it needs, so a missed event costs nothing
that the next event or a routine refresh does not put right.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

log = logging.getLogger(__name__)

MAX_SUBSCRIBERS = 32
QUEUE_SIZE = 256
KEEP_ALIVE = 15.0  # seconds of silence before a comment line is sent
_CLOSE = object()


class Broker:
    """Fans events out to subscribers. ``publish`` may be called from any thread."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._next_id = 0
        self.published = 0

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def subscribers(self) -> int:
        return len(self._subscribers)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return  # nobody can be listening yet
        try:
            loop.call_soon_threadsafe(self._deliver, event, data)
        except RuntimeError:
            pass  # the loop shut down between the check and the call

    def _deliver(self, event: str, data: dict[str, Any]) -> None:
        self._next_id += 1
        self.published += 1
        item = (self._next_id, event, data)
        for queue in self._subscribers:
            if queue.full():
                # A client that has fallen this far behind is told to refetch
                # everything, and what it missed is dropped.
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait((self._next_id, "resync", {}))
            else:
                queue.put_nowait(item)

    def close(self) -> None:
        """End every subscription, so that open connections finish."""
        for queue in self._subscribers:
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(_CLOSE)

    async def subscribe(self, hello: dict[str, Any]) -> AsyncIterator[str]:
        """Yield the stream for one client, already formatted as server-sent events."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._subscribers.add(queue)
        try:
            # A first event straight away tells the client it is connected.
            yield _format(self._next_id, "hello", hello)
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), KEEP_ALIVE)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if item is _CLOSE:
                    return
                yield _format(*item)
        finally:
            self._subscribers.discard(queue)


def _format(event_id: int, event: str, data: dict[str, Any]) -> str:
    return f"id: {event_id}\nevent: {event}\ndata: {json.dumps(data, default=str)}\n\n"

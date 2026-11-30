"""Batches events, and keeps them through an outage."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import Any

from horae_kit.client import MAX_EVENTS, HoraeClient, HoraeError

log = logging.getLogger(__name__)


class Forwarder:
    """Hold events and send them in batches. If Horae cannot be reached they
    wait, up to ``capacity``; past that the oldest are dropped and counted."""

    def __init__(
        self,
        client: HoraeClient,
        *,
        batch: int = 500,
        interval: float = 5.0,
        capacity: int = 50_000,
        max_backoff: float = 300.0,
    ):
        self.client = client
        self.batch = min(batch, MAX_EVENTS)
        self.interval = interval
        self.max_backoff = max_backoff
        self._pending: deque[dict[str, Any]] = deque()
        self._capacity = capacity
        self._wake = asyncio.Event()
        self.sent = 0
        self.dropped = 0
        self.failures = 0  # in a row

    @property
    def waiting(self) -> int:
        return len(self._pending)

    def add(self, event: dict[str, Any]) -> None:
        if len(self._pending) >= self._capacity:
            self._pending.popleft()
            self.dropped += 1
        self._pending.append(event)
        if len(self._pending) >= self.batch:
            self._wake.set()

    async def flush(self) -> bool:
        """Send everything waiting. False if Horae could not be reached, or
        refused; what was not sent is kept."""
        while self._pending:
            events = [self._pending[i] for i in range(min(self.batch, len(self._pending)))]
            try:
                await self.client.send(events)
            except HoraeError as e:
                if e.status is not None and 400 <= e.status < 500 and e.status not in (401, 403, 429):
                    # Horae will never take these as they are. Keeping them
                    # would block everything behind them.
                    log.error("Horae refused %d events, dropping them: %s", len(events), e)
                    self.dropped += len(events)
                else:
                    self.failures += 1
                    return False
            else:
                self.sent += len(events)
            self.failures = 0
            # Only what was sent is removed: more may have arrived, and the
            # oldest may have been dropped, while the request was out.
            for event in events:
                if self._pending and self._pending[0] is event:
                    self._pending.popleft()
        return True

    async def run(self) -> None:
        """Flush every ``interval`` seconds, or sooner when a batch fills.
        Backs off while Horae is unreachable."""
        while True:
            delay = self.interval if not self.failures else self.backoff()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                pass
            self._wake.clear()
            await self.flush()

    def backoff(self) -> float:
        return min(self.max_backoff, self.interval * 2 ** min(self.failures, 10))

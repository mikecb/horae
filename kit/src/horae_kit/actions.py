"""Carries out the actions Horae asks for, and reports what happened.

Horae only asks. This loop decides whether to do it: an action goes ahead only
if the connector has a handler for the operation and its own allow-list says
yes. The allow-list belongs to the connector, not to Horae.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from horae_kit.client import HoraeClient, HoraeError

log = logging.getLogger(__name__)

# Does the operation and returns the value the target had before, if it has one.
Handler = Callable[[dict[str, Any]], Awaitable[Any]]
Allowed = Callable[[dict[str, Any]], bool]


class Refuse(Exception):
    """Raised by a handler that will not do what was asked."""


class ActionLoop:
    def __init__(self, client: HoraeClient, *, poll: float = 30.0):
        self.client = client
        self.poll = poll
        self._handlers: dict[str, tuple[Handler, Allowed]] = {}
        self._wake = asyncio.Event()
        self.done = 0
        self.refused = 0
        self.failed = 0

    def handle(self, operation: str, handler: Handler, allowed: Allowed) -> None:
        """Say how to carry out an operation, and which requests for it to allow.
        ``allowed`` is given the whole action and is asked every time."""
        self._handlers[operation] = (handler, allowed)

    async def run_once(self) -> int:
        """Deal with every action that is due. Returns how many were taken."""
        taken = 0
        for action in await self.client.due():
            taken += await self._carry_out(action)
        return taken

    async def _carry_out(self, action: dict[str, Any]) -> bool:
        operation = action["operation"]
        handler, allowed = self._handlers.get(operation["operation"], (None, None))
        try:
            permitted = handler is not None and bool(allowed(action))
        except Exception:
            log.exception("the allow-list failed for action %s; refusing", action["id"])
            permitted = False
        # Claim even what will be refused, so that it is answered rather than
        # left to time out.
        if await self.client.claim(action["id"]) is None:
            return False
        if not permitted:
            self.refused += 1
            why = "no handler for this operation" if handler is None else "not on the allow-list"
            await self.client.result(action["id"], "refused", note=why)
            return True
        try:
            before = await handler(operation)
        except Refuse as e:
            self.refused += 1
            await self.client.result(action["id"], "refused", note=str(e) or "refused")
        except Exception as e:
            self.failed += 1
            log.exception("action %s failed", action["id"])
            await self.client.result(action["id"], "failed", note=f"{type(e).__name__}: {e}"[:500])
        else:
            self.done += 1
            previous = None if before is None else str(before)
            await self.client.result(action["id"], "succeeded", previous_state=previous)
        return True

    def wake(self) -> None:
        """Look for due actions now instead of at the next poll."""
        self._wake.set()

    async def run(self) -> None:
        """Poll for due actions, and at once when told one is due."""
        listener = asyncio.create_task(self._listen())
        try:
            while True:
                try:
                    await self.run_once()
                except HoraeError as e:
                    log.warning("could not check for actions: %s", e)
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.poll)
                except TimeoutError:
                    pass
                self._wake.clear()
        finally:
            listener.cancel()

    async def _listen(self) -> None:
        """Wake the loop when the stream says an action is due. Polling goes on
        underneath, so nothing depends on the stream staying up."""
        delay = 1.0
        while True:
            try:
                async for name, _ in self.client.stream():
                    delay = 1.0
                    if name in ("hello", "resync", "action.due"):
                        self.wake()
            except HoraeError:
                pass
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

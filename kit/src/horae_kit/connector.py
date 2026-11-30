"""A connector: registration, forwarding and actions in one object."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from horae_kit.actions import ActionLoop, Allowed, Handler
from horae_kit.client import HoraeClient, HoraeError
from horae_kit.forward import Forwarder

log = logging.getLogger(__name__)

HEARTBEAT = 300.0  # seconds; Horae treats a connector as gone after 900


class Connector:
    def __init__(
        self,
        client: HoraeClient,
        *,
        system: str,
        version: str | None = None,
        parts: tuple[str, ...] = ("events",),
        heartbeat: float = HEARTBEAT,
    ):
        self.client = client
        self.system = system
        self.version = version
        self.parts = set(parts)
        self.heartbeat = heartbeat
        self.forwarder = Forwarder(client)
        self.actions = ActionLoop(client)
        self._capabilities: list[dict[str, Any]] = []

    def can(self, operation: str, *, entities: list[str], allowed: Allowed) -> Callable[[Handler], Handler]:
        """Declare an operation this connector can carry out, on which entities,
        and the allow-list that is asked before every one."""

        def declare(handler: Handler) -> Handler:
            self._capabilities.append({"operation": operation, "entities": list(entities)})
            self.actions.handle(operation, handler, allowed)
            self.parts.add("actions")
            return handler

        return declare

    def spec(self) -> dict[str, Any]:
        return {
            "system": self.system,
            "version": self.version,
            "parts": sorted(self.parts),
            "capabilities": self._capabilities,
        }

    def send(self, event: dict[str, Any]) -> None:
        self.forwarder.add(event)

    async def register(self) -> dict[str, Any]:
        return await self.client.register(self.spec())

    async def run(self) -> None:
        """Register and keep registering, forward events, and carry out actions
        if any operation was declared. Runs until cancelled."""
        jobs = [self._beat(), self.forwarder.run()]
        if self._capabilities:
            jobs.append(self.actions.run())
        try:
            await asyncio.gather(*jobs)
        finally:
            await self.forwarder.flush()

    async def _beat(self) -> None:
        while True:
            try:
                await self.register()
            except HoraeError as e:
                log.warning("could not register with Horae: %s", e)
            await asyncio.sleep(self.heartbeat)

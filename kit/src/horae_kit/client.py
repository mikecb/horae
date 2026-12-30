"""A client for Horae's HTTP API, with only the calls a connector makes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterable
from typing import Any

import httpx

MAX_EVENTS = 10_000  # the most Horae takes in one request


class HoraeError(Exception):
    """Horae refused a request, or could not be reached."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class HoraeClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            transport=transport,
        )

    async def __aenter__(self) -> HoraeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._http.aclose()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise HoraeError(f"could not reach Horae: {e}") from e
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = response.text
            raise HoraeError(f"{method} {path}: {response.status_code} {detail}", response.status_code)
        # A delete answers with nothing.
        return response.json() if response.content else None

    async def get(self, path: str, **params: Any) -> Any:
        return await self.request("GET", path, params={k: v for k, v in params.items() if v is not None})

    async def post(self, path: str, body: Any = None) -> Any:
        return await self.request("POST", path, json=body)

    # Who am I, and is it there

    async def whoami(self) -> dict[str, Any]:
        """The token's name, site and roles."""
        return await self.get("/v1/whoami")

    async def health(self) -> dict[str, Any]:
        return await self.get("/v1/health")

    async def register(self, spec: dict[str, Any]) -> dict[str, Any]:
        return await self.post("/v1/connectors", spec)

    # Sending

    async def send(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        """Send events as they happen. Sending the same event twice is harmless."""
        return await self.post("/v1/events", {"events": events})

    async def backfill(
        self, events: Iterable[dict[str, Any]], *, resolution: str = "state", chunk: int = 5000
    ) -> int:
        """Send history, oldest first, in chunks. Returns how many were stored.
        Repeats are skipped by Horae, so a back-fill that was cut short can
        simply be run again from a little before where it stopped."""
        stored, batch = 0, []
        for event in events:
            batch.append(event)
            if len(batch) >= min(chunk, MAX_EVENTS):
                stored += (await self._backfill(batch, resolution))["stored"]
                batch = []
        if batch:
            stored += (await self._backfill(batch, resolution))["stored"]
        return stored

    async def _backfill(self, events: list[dict[str, Any]], resolution: str) -> dict[str, Any]:
        return await self.post("/v1/backfill", {"events": events, "resolution": resolution})

    async def entities(self, entities: list[dict[str, Any]]) -> Any:
        """Declare what exists. Posting an entity again replaces it."""
        return await self.post("/v1/entities", {"entities": entities})

    async def relations(self, relations: list[dict[str, Any]]) -> Any:
        """Declare how things are connected."""
        return await self.post("/v1/relations", {"relations": relations})

    # Acting

    async def due(self) -> list[dict[str, Any]]:
        return await self.get("/v1/actions", due="true")

    async def claim(self, action_id: int) -> dict[str, Any] | None:
        """Take an action. None if it has gone: taken by another, or no longer due."""
        try:
            return await self.post(f"/v1/actions/{action_id}/claim")
        except HoraeError as e:
            if e.status in (404, 409):
                return None
            raise

    async def result(
        self, action_id: int, outcome: str, *, previous_state: str | None = None, note: str | None = None
    ) -> dict[str, Any]:
        body = {"outcome": outcome, "previous_state": previous_state, "note": note}
        return await self.post(f"/v1/actions/{action_id}/result", {k: v for k, v in body.items() if v})

    # Listening

    async def stream(self) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Notices that something changed, as (name, data), starting with "hello".
        Ends when the connection does; the caller reconnects."""
        try:
            async with self._http.stream("GET", "/v1/stream", timeout=httpx.Timeout(30.0, read=60.0)) as r:
                if r.status_code >= 400:
                    raise HoraeError(f"GET /v1/stream: {r.status_code}", r.status_code)
                name, data = None, ""
                async for line in r.aiter_lines():
                    if line.startswith("event:"):
                        name = line[6:].strip()
                    elif line.startswith("data:"):
                        data += line[5:].strip()
                    elif not line and name:
                        yield name, json.loads(data or "{}")
                        name, data = None, ""
        except httpx.HTTPError as e:
            raise HoraeError(f"the stream ended: {e}") from e

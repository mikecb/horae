"""A cap on the size of a request body.

Without one, a body is read into memory in full before anything checks it:
a batch of more than the allowed number of events is refused only after all
of it has arrived. The cap is applied as the body streams in, whatever the
request says its length is.
"""

from __future__ import annotations

import json
from typing import Any

MAX_BODY = 32 * 1024 * 1024  # bytes; a full batch of 10,000 events is a few megabytes


class BodyLimit:
    def __init__(self, app: Any, max_bytes: int = MAX_BODY):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    claimed = int(value)
                except ValueError:
                    claimed = -1
                if not 0 <= claimed <= self.max_bytes:
                    await self._refuse(send)
                    return
        seen = 0
        started = refused = False

        async def counted_receive() -> dict[str, Any]:
            nonlocal seen, refused
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.max_bytes:
                    # Answered here: the framework would otherwise turn any
                    # error raised while reading into a plain 400. The app is
                    # then told the client has gone, so it stops reading.
                    refused = True
                    if not started:
                        await self._refuse(send)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            nonlocal started
            if refused:
                return  # the client already has its answer
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        await self.app(scope, counted_receive, guarded_send)

    async def _refuse(self, send: Any) -> None:
        body = json.dumps({"detail": f"the request body is larger than {self.max_bytes} bytes"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

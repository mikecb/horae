"""The Nomos connector: Nomos's inventory changes, as Horae change events.

Nomos is the platform's inventory. Its `inventory-changes` feed says when a
system is confirmed, retired or changed, and when a device or resource joins
or leaves one. Each is a deliberate change that can explain an anomaly, so
this connector follows the feed and sends each event to Horae as a `change`:
Horae's search for what changed before an anomaly then finds it.

It plays `changes` only, and needs a Horae token with `ingest` (and `read`
too, to name the Horae entity a device event is about, by its MAC). It reads
Nomos as a service client of the identity provider, or with a static token,
and keeps the cursor it has read up to in a small file, so a restart goes on
from there. Horae skips an event it already has, so sending again after a
crash is harmless.

The page for it is docs/connectors/nomos.md.
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from horae_kit.client import HoraeClient, HoraeError
from horae_kit.events import change

log = logging.getLogger(__name__)

SOURCE = "nomos"
FEED = "inventory-changes"
VERSION = "0.1.0"
INTERVAL = 300.0  # seconds between reads
MAX_BYTES = 64 * 1024 * 1024  # never trust a size the sender states


class NomosError(Exception):
    """Nomos refused a read, could not be reached, or sent what is not its feed."""


# -- reading Nomos -----------------------------------------------------------------


def client_token(http: httpx.Client, issuer: str, client_id: str, secret: str) -> str:
    """A client-credentials token from the identity provider (Pocket ID or any
    OpenID Connect provider), found by its discovery document."""
    try:
        config = http.get(f"{issuer.rstrip('/')}/.well-known/openid-configuration").json()
        response = http.post(
            config["token_endpoint"],
            data={"grant_type": "client_credentials"},
            auth=(client_id, secret),
        )
    except (httpx.HTTPError, ValueError, KeyError) as e:
        raise NomosError(f"could not get a token from {issuer}: {e}") from e
    if response.status_code != 200:
        raise NomosError(f"the identity provider refused the client: {response.status_code}")
    token = response.json().get("access_token")
    if not token:
        raise NomosError("the identity provider gave no access token")
    return token


def fetch(http: httpx.Client, base: str, token: str | None, after: str | None) -> list[dict[str, Any]]:
    """The feed's snapshot when nothing has been read, otherwise the changes
    after the cursor, as parsed lines."""
    path = f"/feeds/v1/{FEED}/" + ("snapshot" if after is None else "changes")
    params = {} if after is None else {"after": after}
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with http.stream("GET", base.rstrip("/") + path, params=params, headers=headers) as response:
            if response.status_code != 200:
                raise NomosError(f"GET {path}: {response.status_code}")
            body = b""
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise NomosError(f"GET {path}: more than {MAX_BYTES} bytes")
    except httpx.HTTPError as e:
        raise NomosError(f"could not reach Nomos: {e}") from e
    lines = []
    for number, text in enumerate(body.decode().splitlines(), 1):
        if not text.strip():
            continue
        try:
            line = json.loads(text)
        except json.JSONDecodeError as e:
            raise NomosError(f"line {number}: {e.msg}") from None
        if not isinstance(line, dict) or line.get("feed") != FEED or line.get("v") != 1:
            raise NomosError(f"line {number}: not a line of {FEED}, version 1")
        lines.append(line)
    what = "snapshot" if after is None else "page of changes"
    if not lines or not lines[-1].get("trailer"):
        raise NomosError(f"the {what} has no trailer, so it may be cut short")
    if lines[-1].get("count") != len(lines) - 1:
        raise NomosError(f"the {what} holds a different number of lines than its trailer counts")
    return lines


# -- what Horae is sent --------------------------------------------------------------


def _describe(record: dict[str, Any]) -> str:
    kind = record.get("type")
    system = record.get("system") or "no system"
    subject = record.get("subject") or {}
    what = subject.get("label") or subject.get("item")
    text = {
        "system.confirmed": f"system {system} confirmed in Nomos",
        "system.retired": f"system {system} retired in Nomos",
        "system.owner_changed": f"owner of {system} changed",
        "system.attribute_changed": f"{record.get('attribute') or 'an attribute'} of {system} changed",
        "system.operator_evidence_changed": f"accounts or tenants behind {system} changed",
        "asset.added": f"{what} joined {system}",
        "asset.removed": f"{what} left {system}",
    }.get(kind)
    if kind == "system.composition_changed":
        parts = [f"+{c}" for c in record.get("added") or []] + [f"-{c}" for c in record.get("removed") or []]
        text = f"classes in {system} changed: {' '.join(parts) or 'none'}"
    return text or f"{kind} on {system}" + (f": {what}" if what else "")


def to_events(
    lines: list[dict[str, Any]],
    *,
    entity_for: Callable[[dict[str, Any]], str | None] = lambda record: None,
    types: list[str] | tuple[str, ...] = ("*",),
) -> tuple[list[dict[str, Any]], str | None]:
    """Horae change events for the lines of the feed, and the last cursor.

    An event is about the Horae entity `entity_for` names (the device with
    the subject's MAC), or else about the Nomos system, as `nomos:<system>`.
    Members a system already had when it was confirmed (`initial`) were not
    changed then, and are not sent. `types` keeps only events whose type
    matches one of its shell-style patterns."""
    out, cursor = [], None
    for line in lines:
        if line.get("cursor") is not None:
            cursor = str(line["cursor"])
        if line.get("trailer"):
            continue
        record = line.get("record") or {}
        kind = record.get("type")
        event = (line.get("key") or {}).get("event")
        if not isinstance(kind, str) or not event:
            raise NomosError(f"cursor {cursor}: an event needs a key and a type")
        if record.get("initial") or not any(fnmatch.fnmatchcase(kind, p) for p in types):
            continue
        subject = record.get("subject") or {}
        system = record.get("system")
        entity = entity_for(record) or (f"nomos:{system}" if system else "nomos")
        attributes = {
            "nomos_event": event,
            "nomos_type": kind,
            "nomos_system": system,
            "nomos_item": subject.get("item"),
            "mac": subject.get("mac"),
        }
        out.append(
            change(
                entity,
                _describe(record),
                source=SOURCE,
                time=line.get("effective_at") or line.get("recorded_at"),
                attributes={k: v for k, v in attributes.items() if v is not None},
            )
        )
    return out, cursor


async def macs(horae: HoraeClient) -> dict[str, str]:
    """{MAC: Horae entity} for every entity that carries a `mac` attribute.
    Empty when the token may not read entities."""
    out: dict[str, str] = {}
    offset = 0
    while True:
        try:
            page = await horae.get("/v1/entities", limit=1000, offset=offset)
        except HoraeError as e:
            if e.status == 403:
                return out
            raise
        for e in page:
            mac = (e.get("attributes") or {}).get("mac")
            if isinstance(mac, str) and mac:
                out.setdefault(mac.lower(), e["id"])
        if len(page) < 1000:
            return out
        offset += 1000


# -- following the feed --------------------------------------------------------------


class Follower:
    """Reads the feed from where it last stopped and sends what is new."""

    def __init__(
        self,
        horae: HoraeClient,
        nomos_url: str,
        token: Callable[[], str | None],
        state: Path,
        *,
        types: tuple[str, ...] = ("*",),
        http: httpx.Client | None = None,
    ):
        self.horae = horae
        self.nomos_url = nomos_url
        self.token = token
        self.state = state
        self.types = types
        self.http = http or httpx.Client(timeout=60.0)

    def cursor(self) -> str | None:
        try:
            return json.loads(self.state.read_text()).get("cursor")
        except FileNotFoundError:
            return None

    def _keep(self, cursor: str) -> None:
        tmp = self.state.with_suffix(".tmp")
        tmp.write_text(json.dumps({"cursor": cursor}))
        tmp.replace(self.state)

    async def once(self) -> dict[str, Any]:
        """One read. The snapshot (the last ninety days) goes in as history, so
        it raises no live alert; changes after it go in as they happen, a page
        at a time while Nomos says there is more. The cursor is kept after
        each page, once Horae has what it covers."""
        first = self.cursor()
        known = await macs(self.horae)

        def entity_for(record: dict[str, Any]) -> str | None:
            mac = (record.get("subject") or {}).get("mac")
            return known.get(mac.lower()) if isinstance(mac, str) else None

        after, sent, stored = first, 0, 0
        while True:
            lines = await asyncio.to_thread(fetch, self.http, self.nomos_url, self.token(), after)
            events, cursor = to_events(lines, entity_for=entity_for, types=self.types)
            if events:
                if after is None:
                    stored += await self.horae.backfill(events)
                else:
                    for i in range(0, len(events), 5000):
                        stored += (await self.horae.send(events[i : i + 5000]))["stored"]
            sent += len(events)
            more = after is not None and bool(lines[-1].get("more"))
            if cursor is not None and cursor != after:
                self._keep(cursor)
            else:
                more = False  # a page that moves nothing on is never asked again
            after = cursor or after
            if not more:
                break
        return {"read": "snapshot" if first is None else "changes", "sent": sent, "stored": stored,
                "cursor": after}  # fmt: skip

    async def run(self, interval: float = INTERVAL) -> None:
        spec = {"system": SOURCE, "version": VERSION, "parts": ["changes"], "capabilities": []}
        while True:
            try:
                await self.horae.register(spec)
                log.info("nomos: %s", await self.once())
            except (HoraeError, NomosError) as e:
                log.warning("nomos: %s", e)
            await asyncio.sleep(interval)


def main(argv: list[str] | None = None) -> None:
    env = os.environ.get
    parser = argparse.ArgumentParser(
        prog="horae-nomos", description="Send Nomos's inventory changes to Horae."
    )
    parser.add_argument("--horae-url", default=env("HORAE_URL"), help="Horae's base URL, or HORAE_URL")
    parser.add_argument("--nomos-url", default=env("NOMOS_URL"), help="Nomos's feed URL, or NOMOS_URL")
    parser.add_argument(
        "--state",
        default=env("HORAE_NOMOS_STATE", "horae-nomos.json"),
        help="file keeping the cursor read up to, or HORAE_NOMOS_STATE",
    )
    parser.add_argument(
        "--types",
        default=env("HORAE_NOMOS_TYPES", "*"),
        help="comma-separated event types to send, as shell patterns, or HORAE_NOMOS_TYPES (default: all)",
    )
    parser.add_argument("--interval", type=float, default=float(env("HORAE_NOMOS_INTERVAL", INTERVAL)))
    parser.add_argument("--once", action="store_true", help="read once and stop")
    args = parser.parse_args(argv)
    horae_token = env("HORAE_TOKEN")
    if not args.horae_url or not args.nomos_url or not horae_token:
        parser.error("HORAE_URL, HORAE_TOKEN and NOMOS_URL are needed")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    http = httpx.Client(timeout=60.0)
    issuer, client_id, secret = env("NOMOS_OIDC_ISSUER"), env("NOMOS_CLIENT_ID"), env("NOMOS_CLIENT_SECRET")

    def token() -> str | None:
        if issuer and client_id and secret:
            return client_token(http, issuer, client_id, secret)
        return env("NOMOS_TOKEN") or None

    types = tuple(t.strip() for t in args.types.split(",") if t.strip()) or ("*",)

    async def go() -> None:
        async with HoraeClient(args.horae_url, horae_token) as horae:
            follower = Follower(horae, args.nomos_url, token, Path(args.state), types=types, http=http)
            if args.once:
                print(json.dumps(await follower.once()))
            else:
                await follower.run(args.interval)

    asyncio.run(go())


if __name__ == "__main__":
    main()

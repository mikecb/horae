"""The HTTP API. It is the only way in or out of Horae besides syslog."""

from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from horae import __version__
from horae.config import Settings
from horae.models import (
    BackfillBatch,
    Count,
    Entity,
    EntityBatch,
    Event,
    EventBatch,
    EventPage,
    IngestResult,
    Kind,
    Relation,
    RelationBatch,
    Template,
)
from horae.runtime import Runtime

_bearer = HTTPBearer(auto_error=False)


def _runtime(request: Request) -> Runtime:
    return request.app.state.runtime


def _authorize(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    settings: Settings = request.app.state.runtime.settings
    if settings.auth_disabled:
        return
    presented = credentials.credentials.encode() if credentials else b""
    # Compare against every token so timing does not reveal which one matched.
    ok = False
    for token in settings.tokens:
        ok |= secrets.compare_digest(presented, token.encode())
    if not ok:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "missing or invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


Rt = Annotated[Runtime, Depends(_runtime)]


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime = Runtime(settings)
        app.state.runtime = runtime
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(
        title="Horae",
        version=__version__,
        lifespan=lifespan,
        openapi_url="/v1/openapi.json",
        docs_url="/v1/docs",
        redoc_url=None,
    )

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        """Unauthenticated liveness probe for the container runtime."""
        return {"status": "ok"}

    v1 = APIRouter(prefix="/v1", dependencies=[Depends(_authorize)])

    # Ingest

    @v1.post("/events", response_model=IngestResult, tags=["ingest"])
    async def post_events(batch: EventBatch, rt: Rt) -> IngestResult:
        """Push live events and readings. Safe to retry: repeats are skipped."""
        return await rt.ingest(batch.events, dedupe=True)

    @v1.post("/backfill", response_model=IngestResult, tags=["ingest"])
    async def post_backfill(batch: BackfillBatch, rt: Rt) -> IngestResult:
        """Load history in bulk. Stored events are marked as back-fill so they
        never raise live alerts. Safe to resume: repeats are skipped."""
        return await rt.ingest(
            batch.events, dedupe=True, backfill=True, resolution=batch.resolution
        )

    @v1.get("/events", response_model=EventPage, tags=["events"])
    async def get_events(
        rt: Rt,
        source: str | None = None,
        entity: str | None = None,
        kind: Kind | None = None,
        template_id: int | None = None,
        since: Annotated[datetime | None, Query(description="Inclusive lower bound on event time.")] = None,
        until: Annotated[datetime | None, Query(description="Exclusive upper bound on event time.")] = None,
        backfill: bool | None = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 100,
    ) -> EventPage:
        """List events, newest first. To page back, pass the oldest time seen as `until`."""
        rows = await asyncio.to_thread(
            rt.events.query,
            source=source,
            entity=entity,
            kind=kind,
            template_id=template_id,
            since=since,
            until=until,
            backfill=backfill,
            limit=limit,
        )
        return EventPage(events=[Event(**r) for r in rows])

    @v1.get("/templates", response_model=list[Template], tags=["events"])
    async def get_templates(rt: Rt) -> list[Template]:
        """List the log templates mined so far, with how many stored events match each."""
        counts = await asyncio.to_thread(rt.events.template_counts)
        return [
            Template(**t, count=counts.get(t["id"], 0)) for t in rt.meta.list_templates()
        ]

    # Entities and topology

    @v1.post("/entities", response_model=Count, tags=["topology"])
    async def post_entities(batch: EntityBatch, rt: Rt) -> Count:
        """Declare or replace entities."""
        n = await rt.write(rt.meta.upsert_entities, [e.model_dump() for e in batch.entities])
        return Count(count=n)

    @v1.get("/entities", response_model=list[Entity], tags=["topology"])
    async def get_entities(
        rt: Rt,
        kind: str | None = None,
        source: str | None = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        return rt.meta.list_entities(kind=kind, source=source, limit=limit, offset=offset)

    @v1.get("/entities/{entity_id:path}", response_model=Entity, tags=["topology"])
    async def get_entity(entity_id: str, rt: Rt) -> dict[str, Any]:
        entity = rt.meta.get_entity(entity_id)
        if entity is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such entity")
        return entity

    @v1.delete("/entities/{entity_id:path}", status_code=status.HTTP_204_NO_CONTENT, tags=["topology"])
    async def delete_entity(entity_id: str, rt: Rt) -> None:
        """Delete an entity and its relations. Its events are kept."""

        def remove() -> bool:
            found = rt.meta.delete_entity(entity_id)
            rt.pipeline.forget_entity(entity_id)
            return found

        if not await rt.write(remove):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such entity")

    @v1.post("/relations", response_model=Count, tags=["topology"])
    async def post_relations(batch: RelationBatch, rt: Rt) -> Count:
        """Declare or replace relations between entities."""
        n = await rt.write(rt.meta.upsert_relations, [r.model_dump() for r in batch.relations])
        return Count(count=n)

    @v1.get("/relations", response_model=list[Relation], tags=["topology"])
    async def get_relations(
        rt: Rt,
        subject: str | None = None,
        predicate: str | None = None,
        object: str | None = None,
        entity: Annotated[str | None, Query(description="Match as subject or object.")] = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        return rt.meta.list_relations(
            subject=subject, predicate=predicate, object=object, entity=entity,
            limit=limit, offset=offset,
        )

    @v1.delete("/relations", status_code=status.HTTP_204_NO_CONTENT, tags=["topology"])
    async def delete_relation(subject: str, predicate: str, object: str, rt: Rt) -> None:
        if not await rt.write(rt.meta.delete_relation, subject, predicate, object):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such relation")

    # Health

    @v1.get("/health", tags=["health"])
    async def health(rt: Rt) -> dict[str, Any]:
        """Status of the stores and of ingest."""
        stats = await asyncio.to_thread(rt.events.stats)
        last = stats["last_received"]
        lag = (datetime.now(timezone.utc) - last).total_seconds() if last else None
        syslog = rt.syslog
        return {
            "status": "ok",
            "version": __version__,
            "events": {
                "count": stats["count"],
                "last_received": last,
                "seconds_since_last": lag,
            },
            **rt.meta.counts(),
            "syslog": {
                "enabled": syslog is not None,
                "udp_port": syslog.udp_port if syslog else None,
                "tcp_port": syslog.tcp_port if syslog else None,
                "received": syslog.received if syslog else 0,
                "dropped": syslog.dropped if syslog else 0,
            },
        }

    app.include_router(v1)
    return app

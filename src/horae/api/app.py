"""The HTTP API. It is the only way in or out of Horae besides syslog."""

from __future__ import annotations

import asyncio
import math
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from horae import __version__
from horae.config import Settings
from horae.models import (
    Anomaly,
    ReplayJob,
    ReplayRequest,
    SeriesData,
    SeriesInfo,
    SeriesPoint,
    to_utc,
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
from horae.series import bucket_time, load_frame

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


async def _forecast_server_status(rt: Runtime) -> dict[str, Any]:
    if rt.remote is None:
        return {"configured": False}
    try:
        return {"configured": True, "reachable": True, **await asyncio.to_thread(rt.remote.health)}
    except Exception as exc:
        return {"configured": True, "reachable": False, "error": f"{type(exc).__name__}: {exc}"}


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

    # Series and anomalies

    @v1.get("/series", response_model=list[SeriesInfo], tags=["detect"])
    async def get_series(
        rt: Rt,
        since: Annotated[datetime | None, Query(description="Defaults to the detection history window.")] = None,
    ) -> list[dict[str, Any]]:
        """List the series that events are aggregated into."""
        now = datetime.now(timezone.utc)
        start = to_utc(since) if since else now - timedelta(days=rt.settings.history_days)
        return await asyncio.to_thread(rt.events.series_summary, start, now)

    @v1.get("/series/{series_id:path}", response_model=SeriesData, tags=["detect"])
    async def get_series_data(
        series_id: str,
        rt: Rt,
        since: Annotated[datetime | None, Query(description="Defaults to 24 hours before `until`.")] = None,
        until: Annotated[datetime | None, Query(description="Defaults to now.")] = None,
    ) -> SeriesData:
        """One series on its bucket grid, as detection sees it."""
        bucket = rt.settings.bucket_seconds
        end = to_utc(until) if until else datetime.now(timezone.utc)
        start = to_utc(since) if since else end - timedelta(days=1)
        lo, hi = int(start.timestamp()) // bucket, math.ceil(end.timestamp() / bucket)
        if not 0 < hi - lo <= 20_000:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "range must cover 1 to 20000 buckets")
        frame = await asyncio.to_thread(load_frame, rt.events, lo, hi, bucket, only=series_id)
        if not frame.ids:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no data for that series in the range")
        return SeriesData(
            id=series_id,
            bucket_seconds=bucket,
            points=[
                SeriesPoint(time=bucket_time(lo + i, bucket), value=None if math.isnan(v) else v)
                for i, v in enumerate(frame.values[0].tolist())
            ],
        )

    @v1.get("/anomalies", response_model=list[Anomaly], tags=["detect"])
    async def get_anomalies(
        rt: Rt,
        status_: Annotated[str | None, Query(alias="status", pattern="^(open|closed)$")] = None,
        series: str | None = None,
        entity: str | None = None,
        origin: Annotated[str, Query(pattern="^(live|replay|any)$")] = "live",
        since: Annotated[datetime | None, Query(description="Only anomalies still running after this.")] = None,
        until: Annotated[datetime | None, Query(description="Only anomalies that began before this.")] = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 100,
    ) -> list[Anomaly]:
        """List anomalies, newest first."""
        rows = rt.meta.list_anomalies(
            status=status_, series=series, entity=entity,
            origin=None if origin == "any" else origin,
            since=to_utc(since).isoformat() if since else None,
            until=to_utc(until).isoformat() if until else None,
            limit=limit,
        )
        return [Anomaly.from_row(r) for r in rows]

    @v1.get("/anomalies/{anomaly_id}", response_model=Anomaly, tags=["detect"])
    async def get_anomaly(anomaly_id: int, rt: Rt) -> Anomaly:
        row = rt.meta.get_anomaly(anomaly_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such anomaly")
        return Anomaly.from_row(row)

    # Replay

    @v1.post("/replays", response_model=ReplayJob, status_code=status.HTTP_202_ACCEPTED, tags=["replay"])
    async def post_replay(request: ReplayRequest, rt: Rt) -> dict[str, Any]:
        """Run detection over stored history in the background. One runs at a time."""
        try:
            return rt.start_replay(request.model_dump())
        except RuntimeError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc))
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))

    @v1.get("/replays/{replay_id}", response_model=ReplayJob, tags=["replay"])
    async def get_replay(replay_id: int, rt: Rt) -> dict[str, Any]:
        job = rt.replays.get(replay_id)
        if job is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such replay")
        return job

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
            "detection": {
                "enabled": rt.settings.detect_enabled,
                **rt.detector.status,
                "forecast_server": await _forecast_server_status(rt),
            },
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

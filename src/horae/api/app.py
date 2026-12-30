"""The HTTP API. It is the only way in or out of Horae besides syslog."""

from __future__ import annotations

import asyncio
import math
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from horae import __version__, feeds
from horae.access import DEFAULT_SITE, Access, Grant, role_for
from horae.act import ActionError
from horae.api.limits import BodyLimit
from horae.belief.models import (
    Action,
    ActionResult,
    Approval,
    Decision,
    Hypothesis,
    HypothesisIn,
    HypothesisPatch,
    Intervention,
    InterventionIn,
    Plan,
    Recommendation,
    RivalSet,
    RivalSetIn,
    RivalSetPatch,
    SuggestionIn,
)
from horae.config import Settings
from horae.connectors import PARTS, ConnectorIn
from horae.forecast import FallbackForecaster
from horae.models import (
    AliasIn,
    Anomaly,
    BackfillBatch,
    Count,
    Entity,
    EntityBatch,
    Event,
    EventBatch,
    EventPage,
    Grouping,
    Heartbeat,
    IngestResult,
    Kind,
    Rate,
    Relation,
    RelationBatch,
    ReplayJob,
    ReplayRequest,
    Role,
    RoleIn,
    RolesIn,
    SeriesData,
    SeriesInfo,
    SeriesPoint,
    SummaryBatch,
    Template,
    to_utc,
)
from horae.objectives import Objective, ObjectiveIn
from horae.operations import OPERATIONS
from horae.runtime import Runtime
from horae.series import bucket_time, current_id, load_frame
from horae.stream import MAX_SUBSCRIBERS
from horae.world import NotFitted
from horae.world.service import ScheduleIn, WorldModelIn

_bearer = HTTPBearer(auto_error=False)
# A client that fronts people names the person who clicked.
PERSON_HEADER = "X-Horae-Person"


def _authorize(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Grant:
    """Work out who is asking, and refuse what their roles do not cover."""
    access: Access = request.app.state.access
    if access.settings.auth_disabled:
        grant = access.anonymous
    else:
        presented = credentials.credentials if credentials else None
        grant = (access.check(presented) or access.person(presented)) if presented else None
        if grant is None:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "missing or invalid bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            grant = access.acting(grant, request.headers.get(PERSON_HEADER))
        except PermissionError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
    route = request.scope.get("route")
    needed = role_for(request.method, getattr(route, "path", ""))
    if not needed:
        # Nobody has said who this route is for, so it is for no one.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this route has not been assigned a role")
    if not grant.roles.intersection(needed):
        if "approve" in needed and grant.fronts and grant.person is None:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"this client fronts people: name the person who approved in {PERSON_HEADER}",
            )
        if "approve" in needed and access.settings.approve_needs_person and grant.person is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "approving needs a person")
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"this token lacks the {' or '.join(needed)} role")
    request.state.grant = grant
    return grant


Who = Annotated[Grant, Depends(_authorize)]


def _feed_reader(
    request: Request,
    feed: str,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Grant:
    """Who is reading a feed: a Horae token with the read role, which reads
    every feed of its site, or a service client of the identity provider
    granted this feed. The latter is accepted here and nowhere else."""
    access: Access = request.app.state.access
    if access.settings.auth_disabled:
        grant = access.anonymous
    elif credentials is None:
        grant = None
    else:
        presented = credentials.credentials
        grant = access.check(presented) or access.person(presented) or access.feed_reader(presented)
    if grant is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "missing or invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if feed not in feeds.FEEDS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such feed")
    if "read" not in grant.roles and feed not in grant.feeds:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"this token is not granted the {feed} feed")
    request.state.grant = grant
    return grant


def _feed_runtime(request: Request, grant: Annotated[Grant, Depends(_feed_reader)]) -> Runtime:
    """The runtime of the reader's own site, taken from its grant."""
    return request.app.state.sites[grant.site]


FeedRt = Annotated[Runtime, Depends(_feed_runtime)]
NDJSON = "application/x-ndjson"


def _runtime(request: Request, grant: Who) -> Runtime:
    """The runtime of the caller's own site. The site comes from the token,
    never from the request, so one site cannot ask for another's data."""
    return request.app.state.sites[grant.site]


def _actor(grant: Who) -> str:
    return grant.name


Rt = Annotated[Runtime, Depends(_runtime)]
Actor = Annotated[str, Depends(_actor)]


async def _forecast_server_status(rt: Runtime) -> dict[str, Any]:
    if rt.remote is None:
        return {"configured": False}
    # Whether detection is actually using it: a server can answer a health
    # check and still fail a forecast of every series.
    use = rt.forecaster.status() if isinstance(rt.forecaster, FallbackForecaster) else {}
    try:
        return {"configured": True, "reachable": True, **await asyncio.to_thread(rt.remote.health), **use}
    except Exception as exc:
        return {"configured": True, "reachable": False, "error": f"{type(exc).__name__}: {exc}", **use}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    access = Access(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # One runtime per site: its own stores, detector, hypotheses and plans.
        sites: dict[str, Runtime] = {}
        app.state.sites = sites
        try:
            for name, site_settings in access.site_settings.items():
                sites[name] = Runtime(site_settings, name)
                await sites[name].start()
            app.state.runtime = sites[DEFAULT_SITE]
            yield
        finally:
            for runtime in sites.values():
                await runtime.stop()

    app = FastAPI(
        title="Horae",
        version=__version__,
        lifespan=lifespan,
        openapi_url="/v1/openapi.json",
        docs_url="/v1/docs",
        redoc_url=None,
    )

    app.state.access = access
    app.add_middleware(BodyLimit, max_bytes=settings.max_body_bytes)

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
        return await rt.ingest(batch.events, dedupe=True, backfill=True, resolution=batch.resolution)

    @v1.post("/summaries", tags=["ingest"])
    async def post_summaries(batch: SummaryBatch, rt: Rt) -> dict[str, int]:
        """Load hourly summaries of readings, such as a connector's long-term
        statistics, into the hourly tier. They fill hours that have no raw
        events; where raw events exist, those win. Safe to repeat."""
        rows = [
            {**s.model_dump(), "series": current_id(s.series, rt.pipeline.aliases)} for s in batch.summaries
        ]
        return await rt.write(rt.history.add_summaries, rows)

    @v1.post("/aliases", tags=["ingest"])
    async def post_alias(body: AliasIn, rt: Rt, actor: Actor) -> dict[str, Any]:
        """Record that an entity has been renamed. Its history, raw and summarized,
        moves to the new id, and events still sent under the old id are stored
        under the new. It cannot be undone, so it is written in the audit log."""
        try:
            return await rt.rename_entity(body.old, body.new, actor)
        except ValueError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None

    @v1.get("/aliases", tags=["ingest"])
    def get_aliases(rt: Rt) -> list[dict[str, Any]]:
        """Every former entity id and the id it goes by now."""
        return rt.meta.list_aliases()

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
        templates = await asyncio.to_thread(rt.meta.list_templates)
        return [Template(**t, count=counts.get(t["id"], 0)) for t in templates]

    # Entities and topology

    @v1.post("/entities", response_model=Count, tags=["topology"])
    async def post_entities(batch: EntityBatch, rt: Rt) -> Count:
        """Declare or replace entities."""
        n = await rt.write(rt.meta.upsert_entities, [e.model_dump() for e in batch.entities])
        return Count(count=n)

    @v1.get("/entities", response_model=list[Entity], tags=["topology"])
    def get_entities(
        rt: Rt,
        kind: str | None = None,
        source: str | None = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        return rt.meta.list_entities(kind=kind, source=source, limit=limit, offset=offset)

    @v1.get("/entities/{entity_id:path}", response_model=Entity, tags=["topology"])
    def get_entity(entity_id: str, rt: Rt) -> dict[str, Any]:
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
    def get_relations(
        rt: Rt,
        subject: str | None = None,
        predicate: str | None = None,
        object: str | None = None,
        entity: Annotated[str | None, Query(description="Match as subject or object.")] = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        return rt.meta.list_relations(
            subject=subject,
            predicate=predicate,
            object=object,
            entity=entity,
            limit=limit,
            offset=offset,
        )

    @v1.delete("/relations", status_code=status.HTTP_204_NO_CONTENT, tags=["topology"])
    async def delete_relation(subject: str, predicate: str, object: str, rt: Rt) -> None:
        if not await rt.write(rt.meta.delete_relation, subject, predicate, object):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such relation")

    def _triaged(rt: Runtime, row: dict[str, Any], roles: dict[str, Any] | None = None) -> Anomaly:
        """An anomaly with the objectives it touches and what that makes it worth."""
        touched = rt.objectives.touching(row["series"])
        role = roles.get(row["series"]) if roles is not None else rt.meta.get_role(row["series"])
        troubled = any(o["status"].get("status") in ("at_risk", "breached") for o in touched)
        return Anomaly.from_row(
            {
                **row,
                "objectives": [o["id"] for o in touched],
                "importance": "urgent" if troubled else "relevant" if touched else "informational",
                "behaviour": role["behaviour"] if role else None,
            }
        )

    # Series and anomalies

    @v1.get("/series", response_model=list[SeriesInfo], tags=["detect"])
    async def get_series(
        rt: Rt,
        since: Annotated[
            datetime | None, Query(description="Defaults to the detection history window.")
        ] = None,
    ) -> list[dict[str, Any]]:
        """List the series that events are aggregated into."""
        now = datetime.now(UTC)
        start = to_utc(since) if since else now - timedelta(days=rt.settings.history_days)
        return await asyncio.to_thread(rt.events.series_summary, start, now)

    @v1.get("/series/{series_id:path}", response_model=SeriesData, tags=["detect"])
    async def get_series_data(
        series_id: str,
        rt: Rt,
        since: Annotated[datetime | None, Query(description="Defaults to 24 hours before `until`.")] = None,
        until: Annotated[datetime | None, Query(description="Defaults to now.")] = None,
        resolution: Annotated[
            str,
            Query(
                pattern="^(bucket|hourly|daily)$",
                description="bucket: from raw events, as detection sees it. hourly or daily: "
                "from the summaries kept after raw events go; state:<entity> series too.",
            ),
        ] = "bucket",
    ) -> SeriesData:
        """One series on its bucket grid, or from the hourly or daily summaries.
        A renamed entity's old id reads its history under the new one."""
        series_id = current_id(series_id, rt.pipeline.aliases)
        end = to_utc(until) if until else datetime.now(UTC)
        if resolution != "bucket":
            step = 3600 if resolution == "hourly" else 86400
            start = to_utc(since) if since else end - timedelta(days=1 if step == 3600 else 30)
            if end <= start or (end - start).total_seconds() / step > 20_000:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT, "the range must cover 1 to 20000 steps"
                )
            rows = await asyncio.to_thread(rt.history.read, series_id, resolution, start, end)
            if not rows:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "no summaries for that series in range")
            return SeriesData(
                id=series_id,
                bucket_seconds=step,
                points=[
                    SeriesPoint(
                        time=r["time"],
                        value=r.get("mean", None if "states" in r else r.get("count")),
                        count=r.get("count", r.get("changes")),
                        min=r.get("min"),
                        max=r.get("max"),
                        std=r.get("std"),
                        states=r.get("states"),
                        origin=r["origin"],
                    )
                    for r in rows
                ],
            )
        bucket = rt.settings.bucket_seconds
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
    def get_anomalies(
        rt: Rt,
        status_: Annotated[str | None, Query(alias="status", pattern="^(open|closed)$")] = None,
        series: str | None = None,
        entity: str | None = None,
        origin: Annotated[str, Query(pattern="^(live|replay|any)$")] = "live",
        since: Annotated[
            datetime | None, Query(description="Only anomalies still running after this.")
        ] = None,
        until: Annotated[datetime | None, Query(description="Only anomalies that began before this.")] = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 100,
    ) -> list[Anomaly]:
        """List anomalies, newest first."""
        rows = rt.meta.list_anomalies(
            status=status_,
            series=series,
            entity=entity,
            origin=None if origin == "any" else origin,
            since=to_utc(since).isoformat() if since else None,
            until=to_utc(until).isoformat() if until else None,
            limit=limit,
        )
        roles = rt.meta.roles_of(r["series"] for r in rows)
        return [_triaged(rt, r, roles) for r in rows]

    @v1.get("/anomalies/{anomaly_id}", response_model=Anomaly, tags=["detect"])
    def get_anomaly(anomaly_id: int, rt: Rt) -> Anomaly:
        row = rt.meta.get_anomaly(anomaly_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such anomaly")
        return _triaged(rt, row)

    # Placing: what each series is, and how it is expected to behave

    @v1.get("/placing", tags=["place"])
    def get_placing(rt: Rt) -> dict[str, Any]:
        """How the site's signals are placed: how many under each behaviour and
        on what basis, how many are unplaced or on an entity no connector has
        declared, and how many recent anomalies and open questions are on series
        that would not be investigated automatically with HORAE_PLACING=on."""
        return rt.placer.summary()

    @v1.get("/roles", response_model=list[Role], tags=["place"])
    def get_roles(
        rt: Rt,
        behaviour: str | None = None,
        basis: Annotated[str | None, Query(pattern="^(declared|learned|proposed|asserted)$")] = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        """Every series' role, by series id."""
        return rt.meta.list_roles(behaviour=behaviour, basis=basis, limit=limit, offset=offset)

    @v1.post("/roles", response_model=list[Role], tags=["place"])
    async def post_roles(body: RolesIn, rt: Rt, actor: Actor) -> list[dict[str, Any]]:
        """Say what many series are at once: every series already placed whose
        series id or entity id fits one of the patterns. Returns the roles set;
        an empty list means nothing fitted. A series that first reports later is
        not covered."""
        roles = await rt.write(rt.placer.assert_matching, body.match, body.behaviour, body.note, actor)
        if roles:
            await rt.write(
                rt.meta.audit,
                actor,
                "role.asserted",
                detail={"match": body.match, "behaviour": body.behaviour, "series": len(roles)},
            )
        return roles

    @v1.get("/roles/{series:path}", response_model=Role, tags=["place"])
    def get_role(series: str, rt: Rt) -> dict[str, Any]:
        found = rt.meta.get_role(current_id(series, rt.pipeline.aliases))
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "that series has not been placed")
        return found

    @v1.put("/roles/{series:path}", response_model=Role, tags=["place"])
    async def put_role(series: str, body: RoleIn, rt: Rt, actor: Actor) -> dict[str, Any]:
        """Say what a series is. A person's word outranks a pack's and the
        history's, and stays until it is withdrawn. "none" says it was looked at
        and is part of no behaviour."""
        series = current_id(series, rt.pipeline.aliases)
        try:
            role = await rt.write(rt.placer.assert_role, series, body.behaviour, body.note, actor)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        await rt.write(
            rt.meta.audit, actor, "role.asserted", detail={"series": series, "behaviour": body.behaviour}
        )
        return role

    @v1.delete("/roles/{series:path}", status_code=status.HTTP_204_NO_CONTENT, tags=["place"])
    async def delete_role(series: str, rt: Rt, actor: Actor) -> None:
        """Withdraw what a person said of a series. It is placed afresh at the
        next pass."""
        series = current_id(series, rt.pipeline.aliases)
        if not await rt.write(rt.placer.withdraw, series):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no person has said what that series is")
        await rt.write(rt.meta.audit, actor, "role.withdrawn", detail={"series": series})

    @v1.get("/rates", response_model=list[Rate], tags=["place"])
    def get_rates(
        rt: Rt,
        status_: Annotated[str | None, Query(alias="status", pattern="^(learning|ok|fast|slow)$")] = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
    ) -> list[dict[str, Any]]:
        """Every series placed as a drain or a fill, judged on how fast it
        moves: its usual daily rate, its rate over the latest day, and, where
        it has a limit, how many hours until it gets there (soonest, expected,
        latest). Those out of the ordinary come first, then the nearest to
        their limit. It is a report: it opens no anomaly."""
        return rt.meta.list_rates(status=status_, limit=limit)

    @v1.get("/heartbeats", response_model=list[Heartbeat], tags=["place"])
    def get_heartbeats(
        rt: Rt,
        status_: Annotated[str | None, Query(alias="status", pattern="^(learning|reporting|silent)$")] = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
    ) -> list[dict[str, Any]]:
        """How each series reports as a rule, and which have gone quiet: silent
        for longer than their own history of gaps makes ordinary. The silent
        come first, longest silent at the top. Series placed as "none" are
        left out. It is a report: it opens no anomaly."""
        return rt.meta.list_heartbeats(status=status_, limit=limit)

    @v1.get("/groups", response_model=Grouping, tags=["place"])
    def get_groups(
        rt: Rt,
        since: Annotated[datetime | None, Query(description="Defaults to a day before until.")] = None,
        until: Annotated[datetime | None, Query(description="Defaults to now.")] = None,
    ) -> dict[str, Any]:
        """Anomalies that began together under one part of the structure: a
        device, a room, whatever collects them, one connector, or the whole
        site. A group is named for the smallest part that accounts for the
        burst, with how many series began an anomaly, how many their own
        records make likely, and the chance of that were each acting alone.
        It is a report: it opens no question and closes none."""
        end = to_utc(until) if until else datetime.now(UTC)
        start = to_utc(since) if since else end - timedelta(days=1)
        if start >= end:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "until must be after since")
        return rt.groups.report(start, end)

    @v1.get("/settling", tags=["hypotheses"])
    def get_settling(rt: Rt) -> dict[str, Any]:
        """How the questions opened for anomalies stand: how many have ended
        and how (explained, expected, coincidence, unanswerable), how many
        would end with HORAE_SETTLING=on, why the rest stay open, and the share
        that end explained or expected."""
        return rt.settler.summary()

    # Hypotheses

    def _problem(exc: Exception) -> HTTPException:
        if isinstance(exc, KeyError):
            return HTTPException(status.HTTP_404_NOT_FOUND, "no such rival set")
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))

    async def _test(rt: Runtime, set_id: int) -> None:
        """Test a set after a change. Having too little data yet is not an error."""
        try:
            await rt.write(rt.beliefs.evaluate, set_id)
        except ValueError:
            pass

    @v1.post("/rival-sets", response_model=RivalSet, status_code=status.HTTP_201_CREATED, tags=["hypotheses"])
    async def post_rival_set(body: RivalSetIn, rt: Rt) -> dict[str, Any]:
        """Name an effect to explain and the hypotheses competing to explain it.

        Two rivals are always added: coincidence, and a cause nobody has proposed.
        The set is tested against history straight away."""
        try:
            set_id = await rt.write(rt.beliefs.create_set, body.model_dump())
        except (KeyError, ValueError) as exc:
            raise _problem(exc) from exc
        await _test(rt, set_id)
        return rt.beliefs.describe(set_id)

    @v1.get("/rival-sets", response_model=list[RivalSet], tags=["hypotheses"])
    def get_rival_sets(
        rt: Rt, status_: Annotated[str | None, Query(alias="status", pattern="^(open|closed)$")] = None
    ) -> list[dict[str, Any]]:
        return [rt.beliefs.describe(rs["id"]) for rs in rt.meta.list_rival_sets(status=status_)]

    @v1.get("/rival-sets/{set_id}", response_model=RivalSet, tags=["hypotheses"])
    def get_rival_set(set_id: int, rt: Rt) -> dict[str, Any]:
        found = rt.beliefs.describe(set_id)
        if found is None:
            raise _problem(KeyError(set_id))
        return found

    @v1.patch("/rival-sets/{set_id}", response_model=RivalSet, tags=["hypotheses"])
    async def patch_rival_set(set_id: int, body: RivalSetPatch, rt: Rt) -> dict[str, Any]:
        """Close a set to stop re-testing it, or reopen it."""
        if rt.meta.get_rival_set(set_id) is None:
            raise _problem(KeyError(set_id))
        changes: dict[str, Any] = {"status": body.status}
        if body.status == "open" and rt.meta.get_rival_set(set_id)["status"] == "closed":
            # Settling leaves a set a person reopened alone for its quiet period.
            changes.update(
                outcome=None, outcome_why=None, outcome_at=None, held_since=datetime.now(UTC).isoformat()
            )
        await rt.write(rt.meta.update_rival_set, set_id, changes)
        return rt.beliefs.describe(set_id)

    @v1.post(
        "/rival-sets/{set_id}/hypotheses",
        response_model=RivalSet,
        status_code=status.HTTP_201_CREATED,
        tags=["hypotheses"],
    )
    async def post_hypothesis(set_id: int, body: HypothesisIn, rt: Rt) -> dict[str, Any]:
        """Register another hypothesis in a set, and re-test the set."""
        try:
            await rt.write(rt.beliefs.add_hypothesis, set_id, body.model_dump())
        except (KeyError, ValueError) as exc:
            raise _problem(exc) from exc
        await _test(rt, set_id)
        return rt.beliefs.describe(set_id)

    @v1.post("/rival-sets/{set_id}/suggestions", status_code=status.HTTP_202_ACCEPTED, tags=["hypotheses"])
    async def post_suggestion(set_id: int, body: SuggestionIn, rt: Rt) -> dict[str, Any]:
        """Offer an idea in words, such as "the birds sing more in spring".

        It is kept with the set's notes at once. If an LLM is configured, it
        writes the idea down as up to three testable hypotheses in the
        background, in your name and sharing one unit of prior; an idea it
        cannot express with what is observed comes back as a note saying what
        would have to be measured. The LLM never judges the idea: the test does."""
        try:
            return await rt.suggest(set_id, body.text)
        except KeyError as exc:
            raise _problem(exc) from exc

    @v1.post("/rival-sets/{set_id}/evaluate", tags=["hypotheses"])
    async def evaluate_rival_set(set_id: int, rt: Rt) -> dict[str, Any]:
        """Test the set against history now and return the evidence."""
        try:
            return await rt.write(rt.beliefs.evaluate, set_id)
        except (KeyError, ValueError) as exc:
            raise _problem(exc) from exc

    @v1.get("/rival-sets/{set_id}/evidence", tags=["hypotheses"])
    def get_evidence(
        set_id: int, rt: Rt, limit: Annotated[int, Query(ge=1, le=1000)] = 100
    ) -> list[dict[str, Any]]:
        """Every test run on the set, newest first: how belief has moved."""
        if rt.meta.get_rival_set(set_id) is None:
            raise _problem(KeyError(set_id))
        return rt.meta.list_evidence(set_id, limit=limit)

    @v1.get("/hypotheses", response_model=list[Hypothesis], tags=["hypotheses"])
    def get_hypotheses(
        rt: Rt,
        rival_set_id: int | None = None,
        status_: Annotated[
            str | None, Query(alias="status", pattern="^(registered|testing|supported|refuted|stale)$")
        ] = None,
    ) -> list[dict[str, Any]]:
        return rt.meta.list_hypotheses(rival_set_id=rival_set_id, status=status_)

    @v1.get("/hypotheses/{hypothesis_id}", response_model=Hypothesis, tags=["hypotheses"])
    def get_hypothesis(hypothesis_id: int, rt: Rt) -> dict[str, Any]:
        found = rt.meta.get_hypothesis(hypothesis_id)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such hypothesis")
        return found

    @v1.patch("/hypotheses/{hypothesis_id}", response_model=Hypothesis, tags=["hypotheses"])
    async def patch_hypothesis(hypothesis_id: int, body: HypothesisPatch, rt: Rt) -> dict[str, Any]:
        """Retire a hypothesis. Coincidence and the unproposed cause cannot be retired."""
        found = rt.meta.get_hypothesis(hypothesis_id)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such hypothesis")
        if found["kind"] != "cause":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "only a proposed cause can be retired")
        await rt.write(rt.meta.update_hypothesis, hypothesis_id, {"status": body.status, "posterior": None})
        await _test(rt, found["rival_set_id"])
        return rt.meta.get_hypothesis(hypothesis_id)

    @v1.post("/anomalies/{anomaly_id}/investigate", tags=["hypotheses"])
    async def investigate_anomaly(anomaly_id: int, rt: Rt) -> dict[str, Any]:
        """Propose hypotheses for an anomaly and test them.

        Things that happened shortly before the anomaly are added as candidate
        causes at once. If an LLM is configured it is consulted in the background
        and its proposals appear in the rival set when it answers."""
        try:
            return await rt.investigate(anomaly_id)
        except KeyError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such anomaly") from None

    # Connectors

    @v1.post("/connectors", tags=["connectors"])
    async def register_connector(body: ConnectorIn, rt: Rt, grant: Who) -> dict[str, Any]:
        """A connector says which system it speaks for, which parts it plays and
        what it can carry out. It is known by its token's name. Send this at start
        and every few minutes after; a connector not heard from for fifteen
        minutes is treated as gone, and nothing is marked executable on its word."""
        if body.capabilities and "execute" not in grant.roles:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "listing capabilities needs a token with the execute role"
            )

        def register() -> dict[str, Any]:
            now = datetime.now(UTC)
            known = rt.connectors.register(grant.name, body.model_dump(), now)
            rt.planner.refresh_executable(now)
            return known

        return await rt.write(register)

    @v1.get("/connectors", tags=["connectors"])
    def get_connectors(rt: Rt) -> list[dict[str, Any]]:
        """The connectors that have announced themselves, and whether each is in touch."""
        return rt.connectors.list(datetime.now(UTC))

    @v1.get("/contract", tags=["connectors"])
    async def get_contract(rt: Rt) -> dict[str, Any]:
        """What a connector works to: the parts it can play, the kinds of entity
        each domain knows, and the operations it can be asked for with how each
        is undone."""
        return {
            "parts": list(PARTS),
            "entity_kinds": rt.entity_kinds,
            "operations": [
                {"name": op.name, "params": list(op.params), "summary": op.summary, "undo": op.undo}
                for op in OPERATIONS.values()
            ],
        }

    # Objectives

    @v1.post(
        "/objectives", response_model=Objective, status_code=status.HTTP_201_CREATED, tags=["objectives"]
    )
    async def post_objective(body: ObjectiveIn, rt: Rt) -> dict[str, Any]:
        """Declare a limit, a service-level objective or a budget.

        Objectives are ranked, never added together: limits, then service-level
        objectives, then budgets. Recommendations are chosen against them, and an
        anomaly is urgent only if it touches one that is in trouble."""
        return await rt.write(rt.objectives.create, body.model_dump(mode="json"))

    @v1.get("/objectives", response_model=list[Objective], tags=["objectives"])
    def get_objectives(rt: Rt) -> list[dict[str, Any]]:
        """Every objective with how it stands now, highest-ranked first."""
        return rt.objectives.list()

    @v1.get("/objectives/{objective_id}", response_model=Objective, tags=["objectives"])
    def get_objective(objective_id: int, rt: Rt) -> dict[str, Any]:
        found = rt.objectives.get(objective_id)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such objective")
        return found

    @v1.put("/objectives/{objective_id}", response_model=Objective, tags=["objectives"])
    async def put_objective(objective_id: int, body: ObjectiveIn, rt: Rt) -> dict[str, Any]:
        """Replace an objective's declaration."""
        if rt.meta.get_objective(objective_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such objective")
        await rt.write(rt.meta.update_objective, objective_id, body.model_dump(mode="json"))
        await rt.write(rt.objectives.refresh)
        return rt.objectives.get(objective_id)

    @v1.delete("/objectives/{objective_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["objectives"])
    async def delete_objective(objective_id: int, rt: Rt) -> None:
        if not await rt.write(rt.objectives.delete, objective_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such objective")

    @v1.get("/outcomes", tags=["objectives"])
    def get_outcomes(rt: Rt, limit: Annotated[int, Query(ge=1, le=5000)] = 200) -> list[dict[str, Any]]:
        """What each remedy that was carried out was predicted to change, and what
        was then seen: the level of the effect in the six windows after against the
        six before. It is a before-and-after comparison, not a controlled one."""
        return rt.meta.list_outcomes(limit=limit)

    # World models

    def _world(rt: Runtime, model_id: int) -> dict[str, Any]:
        found = rt.meta.get_world_model(model_id)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such world model")
        return found

    def _shown(wm: dict[str, Any]) -> dict[str, Any]:
        """A world model without its fitted numbers, which are large."""
        return {k: v for k, v in wm.items() if k != "params"} | {"fitted": bool(wm.get("params"))}

    @v1.post("/world-models", status_code=status.HTTP_201_CREATED, tags=["plan"])
    async def post_world_model(body: WorldModelIn, rt: Rt) -> dict[str, Any]:
        """Declare what to predict (targets), from what (drivers), and which
        levers a plan may use. Every lever must be one a pack lets a client set.
        The model is fitted at once if there is enough history, and planned over
        at every step from then on."""
        try:
            wm = await rt.write(rt.worlds.create, body.model_dump())
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        try:
            wm = await rt.fit_world(wm["id"])
        except NotFitted:
            pass  # it will be fitted when there is enough history
        return _shown(wm)

    @v1.get("/world-models", tags=["plan"])
    def get_world_models(rt: Rt) -> list[dict[str, Any]]:
        return [_shown(wm) for wm in rt.meta.list_world_models()]

    @v1.get("/world-models/{model_id}", tags=["plan"])
    def get_world_model(model_id: int, rt: Rt) -> dict[str, Any]:
        """A world model with its report: what was learned, and how well each
        kind of model predicted history it was not fitted on."""
        return _shown(_world(rt, model_id))

    @v1.delete("/world-models/{model_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["plan"])
    async def delete_world_model(model_id: int, rt: Rt) -> None:
        if not await rt.write(rt.worlds.delete, model_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such world model")

    async def _asking(rt: Runtime, model_id: int, call: Any) -> Any:
        _world(rt, model_id)
        try:
            return await call
        except NotFitted as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @v1.post("/world-models/{model_id}/fit", tags=["plan"])
    async def fit_world_model(model_id: int, rt: Rt) -> dict[str, Any]:
        """Fit again now, and score the result on history held back from it."""
        return _shown(await _asking(rt, model_id, rt.fit_world(model_id)))

    @v1.post("/world-models/{model_id}/predict", tags=["plan"])
    async def predict_world_model(model_id: int, rt: Rt, body: ScheduleIn | None = None) -> dict[str, Any]:
        """What the targets would do under a schedule, with a 90% band, and what
        that means for each objective. With no schedule, the levers are left as
        they are. Nothing is changed or recommended."""
        wm = _world(rt, model_id)
        schedule = body.schedule if body else None
        call = asyncio.to_thread(rt.worlds.predict, wm, schedule, datetime.now(UTC))
        return await _asking(rt, model_id, call)

    @v1.post("/world-models/{model_id}/plan", tags=["plan"])
    async def plan_world_model(model_id: int, rt: Rt) -> dict[str, Any]:
        """Plan now. Returns the recommended schedule, or says that leaving
        things as they are is best. Carrying it out still needs approval."""
        rec = await _asking(rt, model_id, rt.plan_world(model_id))
        return {"recommendation": Recommendation(**rec) if rec else None, "leave_as_is": rec is None}

    # Recommendations

    @v1.get("/recommendations", response_model=list[Recommendation], tags=["decide"])
    def get_recommendations(
        rt: Rt,
        rival_set_id: int | None = None,
        status_: Annotated[
            str | None, Query(alias="status", pattern="^(open|accepted|rejected|done|withdrawn)$")
        ] = "open",
    ) -> list[dict[str, Any]]:
        """What Horae suggests doing, best first. Horae never does any of it itself."""
        return rt.decider.annotate(rt.meta.list_recommendations(rival_set_id=rival_set_id, status=status_))

    @v1.get("/recommendations/{rec_id}", response_model=Recommendation, tags=["decide"])
    def get_recommendation(rec_id: int, rt: Rt) -> dict[str, Any]:
        found = rt.meta.get_recommendation(rec_id)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such recommendation")
        return rt.decider.annotate([found])[0]

    @v1.get("/decider", tags=["decide"])
    def get_decider(rt: Rt) -> dict[str, Any]:
        """The learned decision model: how it is used, and its record against the
        rules on the choices people actually made."""
        return {**rt.decider.status(), "error": rt.decider_error}

    @v1.get("/decisions", tags=["decide"])
    def get_decisions(
        rt: Rt,
        state: Annotated[str | None, Query(pattern="^(open|labelled|superseded|expired|failed)$")] = None,
        limit: Annotated[int, Query(ge=1, le=10000)] = 200,
    ) -> list[dict[str, Any]]:
        """The decision log, newest first: each question the decision model was
        asked, its answer, the rules' choice and, once known, the person's. The
        labelled ones are the data a model could be tuned on."""
        return rt.meta.list_decisions(state=state, limit=limit)

    def _decision(verb: str, new_status: str, summary: str):
        @v1.post(
            f"/recommendations/{{rec_id}}/{verb}",
            response_model=Recommendation,
            tags=["decide"],
            summary=summary,
            name=f"{verb}_recommendation",
        )
        async def decide(rec_id: int, rt: Rt, actor: Actor, body: Decision | None = None) -> dict[str, Any]:
            note = body.note if body else None
            try:
                found = await rt.write(rt.planner.decide, rec_id, new_status, note, datetime.now(UTC))
            except ValueError as exc:
                raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
            if found is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "no such recommendation")
            await rt.write(
                rt.meta.audit,
                actor,
                f"recommendation.{new_status}",
                recommendation_id=rec_id,
                detail={"note": note} if note else None,
            )
            return found

    _decision("accept", "accepted", "Say that you will do it.")
    _decision("reject", "rejected", "Decline it. It will not be suggested again for this hypothesis.")
    _decision("done", "done", "Say that an accepted recommendation has been carried out.")

    @v1.post(
        "/interventions", response_model=Intervention, status_code=status.HTTP_201_CREATED, tags=["decide"]
    )
    async def post_intervention(body: InterventionIn, rt: Rt, actor: Actor) -> dict[str, Any]:
        """Report a stretch in which a hypothesis's condition was deliberately held
        on or off. The rival set is re-tested, and evidence from such stretches is
        what lets Horae say a condition causes an effect."""
        try:
            new_id = await rt.write(rt.beliefs.add_intervention, body.model_dump())
        except KeyError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such hypothesis") from None
        row = next(
            i for i in rt.meta.list_interventions(hypothesis_id=body.hypothesis_id) if i["id"] == new_id
        )
        await rt.write(
            rt.meta.audit,
            actor,
            "intervention.reported",
            recommendation_id=body.recommendation_id,
            detail={"hypothesis_id": body.hypothesis_id, "held": body.held},
        )
        await _test(rt, row["rival_set_id"])
        return row

    @v1.get("/interventions", response_model=list[Intervention], tags=["decide"])
    def get_interventions(
        rt: Rt, hypothesis_id: int | None = None, rival_set_id: int | None = None
    ) -> list[dict[str, Any]]:
        return rt.meta.list_interventions(hypothesis_id=hypothesis_id, rival_set_id=rival_set_id)

    @v1.get("/levers", tags=["decide"])
    async def get_levers(rt: Rt) -> list[dict[str, Any]]:
        """Everything the loaded domain packs declare can be done. Horae cannot
        recommend a test or remedy that no lever here covers."""
        return [vars(lv) for lv in rt.levers]

    # Actions

    async def _acting(rt: Runtime, fn, *args):
        """Run an actions call, turning its refusals into HTTP errors."""
        try:
            return await rt.write(fn, *args)
        except KeyError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such recommendation or action") from None
        except ActionError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    @v1.post("/recommendations/{rec_id}/approve", response_model=Plan, tags=["act"])
    async def approve_recommendation(
        rec_id: int, rt: Rt, actor: Actor, body: Approval | None = None
    ) -> dict[str, Any]:
        """Approve a recommendation for a client to carry out.

        Only for recommendations marked `executable`. The reply lists every action
        the plan will ask for, with when. A test holds the device in each state
        for the planned windows in random order, then puts it back. A schedule is
        planned again at every step, so approving one needs `start` set to the
        `plan.start` of the schedule that was looked at."""
        start = body.start if body else None
        return await _acting(rt, rt.actions.approve, rec_id, actor, datetime.now(UTC), start)

    @v1.post("/recommendations/{rec_id}/cancel", response_model=Plan, tags=["act"])
    async def cancel_recommendation(
        rec_id: int, rt: Rt, actor: Actor, body: Decision | None = None
    ) -> dict[str, Any]:
        """Stop an approved plan. What has not happened is dropped, and a device
        already changed is put back."""
        note = body.note if body else None
        return await _acting(rt, rt.actions.cancel, rec_id, actor, datetime.now(UTC), note)

    @v1.get("/actions", response_model=list[Action], tags=["act"])
    def get_actions(
        rt: Rt,
        recommendation_id: int | None = None,
        status_: Annotated[str | None, Query(alias="status")] = None,
        due: Annotated[bool, Query(description="Only approved actions whose time has come.")] = False,
    ) -> list[dict[str, Any]]:
        """Actions a client has been or will be asked to carry out. A client polls
        with `due=true`, claims each one, carries it out and reports the result."""
        if due:
            found = rt.actions.due(datetime.now(UTC))
            return [a for a in found if recommendation_id in (None, a["recommendation_id"])]
        return rt.meta.list_actions(recommendation_id=recommendation_id, status=status_)

    @v1.post("/actions/halt", tags=["act"])
    async def halt_actions(rt: Rt, actor: Actor, body: Decision | None = None) -> dict[str, Any]:
        """Stop everything. Plans in progress are abandoned and devices they changed
        are put back; nothing new can be approved or carried out until resumed."""
        note = body.note if body else None
        stopped = await rt.write(rt.actions.halt, actor, datetime.now(UTC), note)
        return {"halted": True, "plans_stopped": stopped}

    @v1.post("/actions/resume", tags=["act"])
    async def resume_actions(rt: Rt, actor: Actor) -> dict[str, Any]:
        await rt.write(rt.actions.resume, actor)
        return {"halted": False}

    @v1.get("/actions/{action_id}", response_model=Action, tags=["act"])
    def get_action(action_id: int, rt: Rt) -> dict[str, Any]:
        found = rt.meta.get_action(action_id)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such action")
        return found

    @v1.post("/actions/{action_id}/claim", response_model=Action, tags=["act"])
    async def claim_action(action_id: int, rt: Rt, actor: Actor) -> dict[str, Any]:
        """Take a due action to carry out, so that no other client does too."""
        return await _acting(rt, rt.actions.claim, action_id, actor, datetime.now(UTC))

    @v1.post("/actions/{action_id}/result", response_model=Action, tags=["act"])
    async def report_action(action_id: int, body: ActionResult, rt: Rt, actor: Actor) -> dict[str, Any]:
        """Report what happened to a claimed action. A failure or refusal ends
        the plan and puts back anything it had changed."""
        return await _acting(
            rt,
            rt.actions.result,
            action_id,
            body.outcome,
            actor,
            datetime.now(UTC),
            body.previous_state,
            body.note,
        )

    @v1.post("/actions/{action_id}/rollback", response_model=Action, tags=["act"])
    async def rollback_action(action_id: int, rt: Rt, actor: Actor) -> dict[str, Any]:
        """Ask for a remedy that was carried out to be undone. Returns the new action."""
        return await _acting(rt, rt.actions.rollback, action_id, actor, datetime.now(UTC))

    @v1.get("/audit", tags=["act"])
    def get_audit(
        rt: Rt, recommendation_id: int | None = None, limit: Annotated[int, Query(ge=1, le=5000)] = 200
    ) -> list[dict[str, Any]]:
        """Who decided and did what, newest first. Entries are never changed."""
        return rt.meta.list_audit(recommendation_id=recommendation_id, limit=limit)

    # Replay

    @v1.post("/replays", response_model=ReplayJob, status_code=status.HTTP_202_ACCEPTED, tags=["replay"])
    async def post_replay(request: ReplayRequest, rt: Rt) -> dict[str, Any]:
        """Run detection over stored history in the background. One runs at a time."""
        try:
            return rt.start_replay(request.model_dump())
        except RuntimeError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @v1.get("/replays/{replay_id}", response_model=ReplayJob, tags=["replay"])
    async def get_replay(replay_id: int, rt: Rt) -> dict[str, Any]:
        job = rt.replays.get(replay_id)
        if job is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such replay")
        return job

    # Stream

    @v1.get("/stream", tags=["stream"], response_class=StreamingResponse)
    async def stream(rt: Rt) -> StreamingResponse:
        """Server-sent events announcing that something changed.

        The first event is `hello`. After that each event names what changed and
        carries its id, for example `anomaly.opened`, `anomaly.closed`,
        `rival_set.tested`, `recommendation.opened`, `recommendation.<status>`,
        `action.approved`, `action.due`, `action.<status>`, `actions.halted`,
        `actions.resumed` and `objective.<status>`. Fetch the record itself from its own endpoint.

        `resync` means events were dropped because the client fell behind: refetch
        everything. A comment line is sent every 15 seconds to keep the connection
        open. Events are not replayed after a reconnect, so refetch then too."""
        if rt.stream.subscribers >= MAX_SUBSCRIBERS:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "too many stream clients")
        return StreamingResponse(
            rt.stream.subscribe({"version": __version__}),
            media_type="text/event-stream",
            # Stop proxies from caching or buffering the stream.
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Who am I

    @v1.get("/whoami", tags=["health"])
    async def whoami(grant: Who) -> dict[str, Any]:
        """The name, site and roles of the token in use."""
        return {
            "name": grant.name,
            "site": grant.site,
            "roles": sorted(grant.roles),
            "person": grant.person,
            "fronts": grant.fronts,
        }

    # Health

    def _stored_status(rt: Runtime) -> dict[str, Any]:
        """The parts of the health report read from the metadata store."""
        return {
            "counts": rt.meta.counts(),
            "actions": {
                "halted": rt.actions.halted(),
                "in_progress": len(
                    [a for a in rt.meta.list_actions() if a["status"] in ("approved", "dispatched")]
                ),
            },
            "world_models": {
                wm["name"]: "fitted" if wm["fitted_at"] else "waiting for data"
                for wm in rt.meta.list_world_models()
            },
            "connectors": {
                c["name"]: "online" if c["online"] else "offline"
                for c in rt.connectors.list(datetime.now(UTC))
            },
        }

    @v1.get("/health", tags=["health"])
    async def health(rt: Rt) -> dict[str, Any]:
        """Status of the stores and of ingest."""
        stats = await asyncio.to_thread(rt.events.stats)
        stored = await asyncio.to_thread(_stored_status, rt)
        last = stats["last_received"]
        lag = (datetime.now(UTC) - last).total_seconds() if last else None
        syslog = rt.syslog
        return {
            "status": "ok",
            "version": __version__,
            "site": rt.site,
            "events": {
                "count": stats["count"],
                "last_received": last,
                "seconds_since_last": lag,
            },
            **stored["counts"],
            "detection": {
                "enabled": rt.settings.detect_enabled,
                **rt.detector.status,
                "forecast_server": await _forecast_server_status(rt),
            },
            "actions": {"mode": rt.actions.mode, **stored["actions"]},
            "world_models": stored["world_models"],
            "connectors": stored["connectors"],
            "objectives": {
                state: sum(1 for st in rt.objectives.statuses.values() if st.get("status") == state)
                for state in ("ok", "at_risk", "breached", "unknown")
            },
            "stream": {"clients": rt.stream.subscribers, "events_published": rt.stream.published},
            "llm": rt.llm.status() if rt.llm else {"backend": None, "error": rt.llm_error},
            "history": await asyncio.to_thread(rt.history.status),
            # Which calendar conditions the site's location allows. The location
            # itself is not shown.
            "calendar": {
                "day_length": rt.settings.latitude is not None,
                "sun": rt.settings.latitude is not None and rt.settings.longitude is not None,
            },
            "decider": {
                "mode": rt.decider.mode,
                "model": getattr(rt.decider.model, "name", None),
                "error": rt.decider_error or getattr(rt.decider.model, "last_error", None),
            },
            "syslog": {
                "enabled": syslog is not None,
                "udp_port": syslog.udp_port if syslog else None,
                "tcp_port": syslog.tcp_port if syslog else None,
                "received": syslog.received if syslog else 0,
                "dropped": syslog.dropped if syslog else 0,
                "oversized": syslog.oversized if syslog else 0,
            },
        }

    app.include_router(v1)

    # The family's feeds (docs/feeds.md). Not under /v1: the path is the one
    # every publisher in the platform serves, so one reader follows them all.
    feed_router = APIRouter(prefix="/feeds/v1", tags=["feeds"])

    @feed_router.get("/{feed}/snapshot", response_class=PlainTextResponse)
    def feed_snapshot(rt: FeedRt, request: Request, feed: str, as_of: str | None = None) -> PlainTextResponse:
        """Every record of the feed, then a trailer naming the cursor to follow
        changes from; as of a past time, in recorded time, if given."""
        if set(request.query_params) - {"as_of"}:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown parameter")
        try:
            when = feeds.parse_time(as_of) if as_of else None
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "as_of is a date or a time") from None
        return PlainTextResponse(feeds.body(feeds.snapshot(rt.meta, feed, when)), media_type=NDJSON)

    @feed_router.get("/{feed}/changes", response_class=PlainTextResponse)
    def feed_changes(
        rt: FeedRt, request: Request, feed: str, after: str | None = None, limit: str | None = None
    ) -> PlainTextResponse:
        """A page of the feed's lines after a cursor, in order, then a trailer
        saying whether there is more (FEED-CONVENTION v0.3)."""
        if set(request.query_params) - {"after", "limit"}:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown parameter")
        if after is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "after: a cursor, or 0 for everything")
        try:
            lines = feeds.page(rt.meta, feed, after, int(limit) if limit is not None else feeds.LIMIT)
        except ValueError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from None
        return PlainTextResponse(feeds.body(lines), media_type=NDJSON)

    app.include_router(feed_router)
    return app

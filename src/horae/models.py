"""The event model and the other records the API exchanges."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

Kind = Literal["reading", "state", "log", "change"]
Resolution = Literal["state", "statistics"]

MAX_BATCH = 10_000


def to_utc(t: datetime) -> datetime:
    """Normalize to an aware UTC datetime. Naive times are taken as UTC."""
    if t.tzinfo is None:
        return t.replace(tzinfo=UTC)
    return t.astimezone(UTC)


class EventIn(BaseModel):
    """One immutable, timestamped record from a source.

    An event carries at least one of a numeric ``value``, a discrete ``state``
    or a free-text ``message``.
    """

    time: datetime = Field(description="When it happened. Naive times are taken as UTC.")
    source: str = Field(min_length=1, description="The system that reported it, e.g. home_assistant.")
    entity: str | None = Field(default=None, description="Identifier of the thing it is about.")
    kind: Kind | None = Field(
        default=None,
        description=(
            "reading: a numeric sample. state: a discrete state. log: free text. "
            "change: a deliberate change such as an update, deploy or setpoint change. "
            "Inferred from the payload when omitted."
        ),
    )
    value: float | None = None
    state: str | None = None
    unit: str | None = None
    message: str | None = None
    severity: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self) -> EventIn:
        if self.value is None and self.state is None and self.message is None:
            raise ValueError("an event needs at least one of value, state or message")
        self.time = to_utc(self.time)
        if self.kind is None:
            if self.value is not None:
                self.kind = "reading"
            elif self.state is not None:
                self.kind = "state"
            else:
                self.kind = "log"
        return self


class EventBatch(BaseModel):
    events: list[EventIn] = Field(max_length=MAX_BATCH)


class BackfillBatch(EventBatch):
    resolution: Resolution = Field(
        default="state",
        description="state: full-resolution history. statistics: summarized history.",
    )


class Event(EventIn):
    """A stored event."""

    received: datetime
    template_id: int | None = Field(default=None, description="Log template the message was assigned to.")
    backfill: bool = False
    resolution: Resolution | None = None


class EventPage(BaseModel):
    events: list[Event]


class IngestResult(BaseModel):
    accepted: int = Field(description="Events in the request.")
    stored: int = Field(description="Events written.")
    duplicates: int = Field(description="Events skipped because they were already stored.")


class Entity(BaseModel):
    id: str = Field(min_length=1)
    kind: str = Field(default="unknown", description="Entity type, ideally a Brick term where one fits.")
    name: str | None = None
    source: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class EntityBatch(BaseModel):
    entities: list[Entity] = Field(max_length=MAX_BATCH)


class Relation(BaseModel):
    subject: str = Field(min_length=1)
    predicate: str = Field(
        min_length=1,
        description="What the subject is to the object. part_of, located_in, provided_by, connects_to, "
        "runs_on, depends_on and member_of say the subject rests on the object; contains, feeds, serves "
        "and owns say the object rests on the subject. Any other is kept and not read as dependence.",
    )
    object: str = Field(min_length=1)
    source: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class RelationBatch(BaseModel):
    relations: list[Relation] = Field(max_length=MAX_BATCH)


class Template(BaseModel):
    id: int
    template: str
    count: int = Field(description="Stored events assigned to this template.")
    first_seen: datetime
    updated: datetime = Field(description="When the template text last changed.")


class Anomaly(BaseModel):
    """A span where a series stayed outside its forecast."""

    id: int | None = None
    series: str
    entity: str | None = None
    template_id: int | None = None
    start: datetime
    end: datetime = Field(description="End of the latest bucket outside the forecast.")
    status: Literal["open", "closed"]
    direction: Literal["high", "low"]
    peak_score: float = Field(description="Largest deviation, in forecast standard deviations.")
    peak_time: datetime
    peak_observed: float | None = None
    peak_expected: float | None = None
    model: str = Field(description="Forecaster that produced the expectation.")
    origin: Literal["live", "replay"] = "live"
    objectives: list[int] = Field(
        default_factory=list, description="Objectives defined on this anomaly's series."
    )
    importance: Literal["urgent", "relevant", "informational"] = Field(
        default="informational",
        description=(
            "urgent: it touches an objective that is at risk or breached. relevant: it touches an "
            "objective that is fine. informational: it touches none."
        ),
    )

    behaviour: str | None = Field(
        default=None,
        description=(
            "What its series is placed as: envelope, drain, fill and so on, or unplaced. "
            "Null if the series has not been looked at yet. The detector judges every series "
            "as an envelope, so an anomaly on anything else says less than it seems to."
        ),
    )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Anomaly:
        return cls(**{**row, "start": row["start_time"], "end": row["end_time"]})


class SeriesInfo(BaseModel):
    id: str = Field(description="reading:<entity> or template:<template id>.")
    events: int
    first: datetime
    last: datetime


class SeriesPoint(BaseModel):
    time: datetime
    value: float | None = Field(description="The mean reading, or the count of log lines.")
    # From the hourly and daily tiers only.
    count: int | None = Field(default=None, description="Readings or log lines summarized.")
    min: float | None = None
    max: float | None = None
    std: float | None = None
    states: dict[str, float] | None = Field(
        default=None, description="For a state series, the seconds spent in each state."
    )
    origin: Literal["events", "summary"] | None = Field(
        default=None, description="Rolled up from raw events, or sent as a summary."
    )


class SummaryIn(BaseModel):
    """One hour of a reading, summarized elsewhere (a connector's long-term statistics)."""

    series: str = Field(pattern=r"^reading:.+", description="reading:<entity>.")
    start: datetime = Field(description="The start of the hour, in UTC.")
    mean: float = Field(allow_inf_nan=False)
    min: float | None = Field(default=None, allow_inf_nan=False)
    max: float | None = Field(default=None, allow_inf_nan=False)
    count: int | None = Field(default=None, ge=1, description="Readings summarized, if known.")

    @model_validator(mode="after")
    def _check(self) -> SummaryIn:
        self.start = to_utc(self.start)
        if self.start.minute or self.start.second or self.start.microsecond:
            raise ValueError("start must be the start of an hour")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min is above max")
        return self


class AliasIn(BaseModel):
    old: str = Field(min_length=1, max_length=255, description="The entity id it went by.")
    new: str = Field(min_length=1, max_length=255, description="The entity id it goes by now.")

    @model_validator(mode="after")
    def _check(self) -> AliasIn:
        if self.old == self.new:
            raise ValueError("old and new must differ")
        return self


class SummaryBatch(BaseModel):
    resolution: Literal["hour"] = "hour"
    summaries: list[SummaryIn] = Field(max_length=MAX_BATCH)


class SeriesData(BaseModel):
    id: str
    bucket_seconds: int
    points: list[SeriesPoint]


class InjectionSpec(BaseModel):
    per_series: int = Field(default=3, ge=1, le=100, description="Faults added to each series.")
    magnitude: float = Field(
        default=5.0,
        gt=0,
        description="Shift, in spreads of the series: its robust spread, or detection's floor if larger.",
    )
    duration: int = Field(default=12, ge=1, description="Length of each fault, in buckets.")
    seed: int = 0


class ReplayRequest(BaseModel):
    since: datetime
    until: datetime
    series: str | None = Field(default=None, description="Glob over series ids, e.g. reading:sensor.*")
    forecaster: Literal["baseline", "timesfm"] | None = Field(
        default=None, description="Defaults to what live detection uses."
    )
    threshold: float | None = Field(default=None, gt=0)
    min_buckets: int | None = Field(default=None, ge=1)
    inject: InjectionSpec | None = Field(
        default=None, description="Add synthetic faults and report how many are found."
    )
    record: bool = Field(default=False, description="Store the anomalies found, with origin replay.")

    @model_validator(mode="after")
    def _check(self) -> ReplayRequest:
        self.since, self.until = to_utc(self.since), to_utc(self.until)
        if self.until <= self.since:
            raise ValueError("until must be after since")
        if self.record and self.inject:
            raise ValueError("anomalies from injected faults cannot be recorded")
        return self


class ReplayJob(BaseModel):
    id: int
    status: Literal["running", "done", "failed"]
    progress: float
    request: dict[str, Any]
    report: dict[str, Any] | None = None
    error: str | None = None


class Count(BaseModel):
    count: int


class Role(BaseModel):
    """What one series is placed as, and on what basis."""

    series: str
    behaviour: str = Field(
        description="envelope, rhythm, heartbeat, drain, fill, follows, balance, never, "
        "none (looked at, and part of no behaviour) or unplaced (nothing accounts for it yet)."
    )
    basis: Literal["declared", "learned", "proposed", "asserted"] | None = Field(
        description="declared by a pack, learned from the shape of its history, proposed by the LLM and "
        "not contradicted by the history, or asserted by a person. Null when unplaced."
    )
    proposed: str | None = Field(
        default=None, description="What the LLM proposed, whether or not the history has borne it out."
    )
    proposed_why: str | None = None
    asked_at: datetime | None = Field(default=None, description="When the LLM was asked. It is asked once.")
    pack: str | None = None
    rule: str | None = Field(default=None, description="The pack's behaviour that fitted.")
    provisional: bool = Field(description="False once a person, or a pack and the history together, say so.")
    shape: dict[str, Any] = Field(description="What the history looked like when it was last read.")
    entity: str | None = None
    unit: str | None = None
    identified: bool = Field(description="Whether a connector has declared the entity.")
    entity_kind: str | None = None
    system: str | None = Field(default=None, description="The Nomos system its entity is tied to, if any.")
    note: str | None = None
    actor: str | None = None
    placed_at: datetime
    updated: datetime


class RoleIn(BaseModel):
    behaviour: Literal[
        "envelope", "rhythm", "heartbeat", "drain", "fill", "follows", "balance", "never", "none"
    ]
    note: str = Field(default="", max_length=500, description="Why, for whoever reads it next.")


class RolesIn(RoleIn):
    match: list[str] = Field(
        min_length=1,
        max_length=200,
        description="Series ids or entity ids, each of which may use * and ? as wildcards.",
    )


class Rate(BaseModel):
    """How one drain or fill stands: its rate, and when it reaches its limit."""

    series: str
    behaviour: Literal["drain", "fill"]
    unit: str | None = None
    status: Literal["learning", "ok", "fast", "slow"] = Field(
        description="learning: under a week of earlier days. fast or slow: the latest day's movement is far "
        "from the usual day's."
    )
    score: float | None = Field(
        default=None, description="The latest day against the earlier ones, in robust standard deviations."
    )
    rate_now: float | None = Field(default=None, description="Movement over the latest day, in the unit.")
    rate_usual: float | None = Field(default=None, description="The median day's movement.")
    days: int = Field(description="Earlier days the latest is judged against.")
    resets: int
    level: float | None = None
    limit_level: float | None = Field(
        default=None, description="The level it is heading for, if one is known."
    )
    limit_basis: str | None = Field(
        default=None,
        description="percentage, resets (the level it was reset from before), "
        "reset by the clock, or unknown.",
    )
    hours_soonest: float | None = Field(default=None, description="Hours to the limit at a fast day's rate.")
    hours_expected: float | None = Field(default=None, description="Hours to the limit at the median rate.")
    hours_latest: float | None = Field(default=None, description="Hours to the limit at a slow day's rate.")
    since: datetime | None = Field(default=None, description="When it came to its present status.")
    checked_at: datetime


class GroupedAnomaly(BaseModel):
    id: int | None = None
    series: str


class Group(BaseModel):
    """Anomalies that began together under one part of the structure."""

    part: str = Field(
        description="The smallest part that accounts for them: an entity (a device, a room, whatever "
        "collects them), source:<name> for everything one connector sends, or site."
    )
    part_kind: str | None = Field(
        default=None, description="The part's kind: an entity kind, source or site."
    )
    part_name: str | None = None
    start_time: datetime = Field(description="When the first of them began.")
    end_time: datetime = Field(description="When the last of them began.")
    series: int = Field(description="Series under the part that began an anomaly in the window.")
    series_under_part: int = Field(description="Series under the part in all.")
    expected: float = Field(description="How many would begin one in such a window, by their own records.")
    chance: float = Field(description="The chance of this many or more, were each series acting alone.")
    others_at_the_time: int = Field(description="Series outside the part that began one in the same window.")
    anomalies: list[GroupedAnomaly]


class Grouping(BaseModel):
    since: datetime
    until: datetime
    anomalies: int = Field(description="Anomalies that began in the range.")
    grouped: int = Field(description="How many of them are in a group.")
    groups: list[Group]
    questions_if_grouped: int = Field(
        description="One for each group and one for each anomaly in none: what a person would face."
    )
    relations_not_read: int = Field(
        description="Relations whose predicate says nothing of what rests on what, and were not followed."
    )


class Heartbeat(BaseModel):
    """How one series reports as a rule, and whether it has gone quiet."""

    series: str
    status: Literal["learning", "reporting", "silent"] = Field(
        description="learning: under two weeks of history or under 30 gaps. silent: quiet for longer than "
        "its own history makes ordinary."
    )
    readings: int
    days: float = Field(description="Days between its first and last reading in the history window.")
    usual_gap: float | None = Field(default=None, description="The median gap between readings, in seconds.")
    longest_gap: float | None = Field(default=None, description="The longest gap seen, in seconds.")
    expected_within: float | None = Field(
        default=None, description="Seconds it may stay quiet before that is out of the ordinary."
    )
    last: datetime = Field(description="Its latest reading.")
    silent_for: float | None = Field(default=None, description="Seconds since its latest reading, if silent.")
    since: datetime | None = Field(default=None, description="When it came to its present status.")
    learned_at: datetime
    checked_at: datetime

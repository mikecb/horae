"""The event model and the other records the API exchanges."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

Kind = Literal["reading", "state", "log", "change"]
Resolution = Literal["state", "statistics"]

MAX_BATCH = 10_000


def to_utc(t: datetime) -> datetime:
    """Normalize to an aware UTC datetime. Naive times are taken as UTC."""
    if t.tzinfo is None:
        return t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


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
    def _check(self) -> "EventIn":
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
    template_id: int | None = Field(
        default=None, description="Log template the message was assigned to."
    )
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
    predicate: str = Field(min_length=1, description="e.g. feeds, contains, serves, connects_to, same_as.")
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


class Count(BaseModel):
    count: int

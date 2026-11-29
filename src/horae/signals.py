"""Signals: the observable things a hypothesis can be about.

A signal is evaluated to one number per bucket. It is the common vocabulary
for both sides of a hypothesis: the effect to be explained and the condition
claimed to cause it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from horae.models import Kind, to_utc
from horae.series import bucket_time, load_frame
from horae.store import EventStore, MetaStore


class SeriesSignal(BaseModel):
    """A series as it is: the mean reading, or the count of log lines, per bucket."""

    kind: Literal["series"]
    series: str = Field(description="reading:<entity> or template:<id>.")


class ExceedsSignal(BaseModel):
    """True while a reading series is above or below a limit."""

    kind: Literal["exceeds"]
    series: str
    above: float | None = None
    below: float | None = None

    @model_validator(mode="after")
    def _check(self) -> ExceedsSignal:
        if self.above is None and self.below is None:
            raise ValueError("give above, below or both")
        return self


class AnomalySignal(BaseModel):
    """True while an anomaly is recorded on a series or entity."""

    kind: Literal["anomaly"]
    series: str | None = None
    entity: str | None = None

    @model_validator(mode="after")
    def _check(self) -> AnomalySignal:
        if (self.series is None) == (self.entity is None):
            raise ValueError("give exactly one of series or entity")
        return self


class StateSignal(BaseModel):
    """True while an entity is in one of the given states."""

    kind: Literal["state"]
    entity: str
    state: str | list[str]


class EventSignal(BaseModel):
    """The number of matching events per bucket."""

    kind: Literal["event"]
    source: str | None = None
    entity: str | None = None
    event_kind: Kind | None = None
    template_id: int | None = None
    contains: str | None = Field(default=None, description="Text the message must contain.")

    @model_validator(mode="after")
    def _check(self) -> EventSignal:
        if all(
            v is None for v in (self.source, self.entity, self.event_kind, self.template_id, self.contains)
        ):
            raise ValueError("an event signal needs at least one filter")
        return self


class AfterSignal(BaseModel):
    """True from a moment onward: a change point."""

    kind: Literal["after"]
    time: datetime

    @model_validator(mode="after")
    def _check(self) -> AfterSignal:
        self.time = to_utc(self.time)
        return self


Effect = Annotated[
    SeriesSignal | ExceedsSignal | AnomalySignal | StateSignal | EventSignal,
    Field(discriminator="kind"),
]
Condition = Annotated[
    ExceedsSignal | AnomalySignal | StateSignal | EventSignal | AfterSignal,
    Field(discriminator="kind"),
]


@dataclass
class Context:
    events: EventStore
    meta: MetaStore
    bucket: int


def evaluate(spec: dict[str, Any], ctx: Context, lo: int, hi: int) -> tuple[np.ndarray, str]:
    """Evaluate a signal over buckets [lo, hi).

    Returns the values and their type: ``value`` (may hold NaN where unknown),
    ``count`` or ``bool``.
    """
    n = hi - lo
    kind = spec["kind"]
    start, end = bucket_time(lo, ctx.bucket), bucket_time(hi, ctx.bucket)

    if kind in ("series", "exceeds"):
        frame = load_frame(ctx.events, lo, hi, ctx.bucket, only=spec["series"])
        is_count = spec["series"].startswith("template:")
        if frame.ids:
            values = frame.values[0]
        else:
            values = np.zeros(n) if is_count else np.full(n, np.nan)
        if kind == "series":
            return values, "count" if is_count else "value"
        out = np.zeros(n, dtype=bool)
        with np.errstate(invalid="ignore"):
            if spec.get("above") is not None:
                out |= values > spec["above"]
            if spec.get("below") is not None:
                out |= values < spec["below"]
        return out, "bool"

    if kind == "anomaly":
        out = np.zeros(n, dtype=bool)
        rows = ctx.meta.list_anomalies(
            series=spec.get("series"),
            entity=spec.get("entity"),
            since=start.isoformat(),
            until=end.isoformat(),
            limit=100_000,
        )
        for a in rows:
            a_lo = int(datetime.fromisoformat(a["start_time"]).timestamp()) // ctx.bucket
            a_hi = int(datetime.fromisoformat(a["end_time"]).timestamp()) // ctx.bucket
            out[max(a_lo - lo, 0) : max(a_hi - lo, 0)] = True
        return out, "bool"

    if kind == "state":
        wanted = {spec["state"]} if isinstance(spec["state"], str) else set(spec["state"])
        out = np.zeros(n, dtype=bool)
        changes = ctx.events.state_changes(spec["entity"], start, end)
        for (t, state), following in zip(changes, changes[1:] + [(end, None)]):
            if state in wanted:
                a = max(int(t.timestamp()) // ctx.bucket - lo, 0)
                # The bucket in which the state ends still counts as in it.
                b = min(int(following[0].timestamp() - 1e-6) // ctx.bucket - lo + 1, n)
                out[a:b] = True
        return out, "bool"

    if kind == "event":
        out = np.zeros(n)
        for b, count in ctx.events.event_counts(spec, start, end, ctx.bucket):
            out[b - lo] = count
        return out, "count"

    if kind == "after":
        at = int(
            to_utc(
                datetime.fromisoformat(spec["time"]) if isinstance(spec["time"], str) else spec["time"]
            ).timestamp()
        )
        return (np.arange(lo, hi) * ctx.bucket) >= at, "bool"

    raise ValueError(f"unknown signal kind {kind!r}")

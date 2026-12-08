"""Signals: the observable things a hypothesis can be about.

A signal is evaluated to one number per bucket. It is the common vocabulary
for both sides of a hypothesis: the effect to be explained and the condition
claimed to cause it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Annotated, Any, Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from horae import solar
from horae.models import Kind, to_utc
from horae.series import bucket_time, current_id, load_frame, local_times
from horae.store import EventStore, MetaStore

if TYPE_CHECKING:
    from horae.history import History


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


class CalendarSignal(BaseModel):
    """True while the calendar or the sun is as given: a cause outside the system,
    such as the season, the day of the week or daylight.

    Every field given must hold. Months, weekdays and hours are in the site's
    local time; day length and the sun need the site's latitude (and, for the
    sun, longitude)."""

    kind: Literal["calendar"]
    months: list[Annotated[int, Field(ge=1, le=12)]] | None = Field(
        default=None, description="Months, 1 for January to 12 for December."
    )
    weekdays: list[Annotated[int, Field(ge=0, le=6)]] | None = Field(
        default=None, description="Days of the week, 0 for Monday to 6 for Sunday."
    )
    hour_from: int | None = Field(default=None, ge=0, le=23, description="Local hour the span starts.")
    hour_to: int | None = Field(
        default=None, ge=1, le=24, description="Local hour it ends, exclusive. May wrap past midnight."
    )
    daylight_above: float | None = Field(default=None, ge=0, le=24, description="Hours of daylight.")
    daylight_below: float | None = Field(default=None, ge=0, le=24, description="Hours of daylight.")
    sun: Literal["up", "down"] | None = None

    @model_validator(mode="after")
    def _check(self) -> CalendarSignal:
        if (self.hour_from is None) != (self.hour_to is None):
            raise ValueError("give hour_from and hour_to together")
        if self.hour_from is not None and self.hour_from == self.hour_to:
            raise ValueError("hour_from and hour_to must differ")
        if self.months == [] or self.weekdays == []:
            raise ValueError("an empty list of months or weekdays never holds")
        if (
            self.daylight_above is not None
            and self.daylight_below is not None
            and self.daylight_above >= self.daylight_below
        ):
            raise ValueError("daylight_above must be less than daylight_below")
        given = (self.months, self.weekdays, self.hour_from, self.sun)
        given += (self.daylight_above, self.daylight_below)
        if all(v is None for v in given):
            raise ValueError("a calendar signal needs at least one of its fields")
        return self


def needs_location(spec: dict[str, Any]) -> str | None:
    """What a signal needs to know of the site's location, if anything: "latitude"
    for day length, "both" for the sun."""
    if spec.get("kind") != "calendar":
        return None
    if spec.get("sun") is not None:
        return "both"
    if spec.get("daylight_above") is not None or spec.get("daylight_below") is not None:
        return "latitude"
    return None


def check_location(spec: dict[str, Any], ctx: Context) -> None:
    """Refuse a signal that needs a location the site has not been given."""
    need = needs_location(spec)
    if need and ctx.latitude is None:
        raise ValueError("day length and the sun need the site's latitude: set HORAE_LATITUDE")
    if need == "both" and ctx.longitude is None:
        raise ValueError("whether the sun is up needs the site's longitude: set HORAE_LONGITUDE")


Effect = Annotated[
    SeriesSignal | ExceedsSignal | AnomalySignal | StateSignal | EventSignal,
    Field(discriminator="kind"),
]
Condition = Annotated[
    ExceedsSignal | AnomalySignal | StateSignal | EventSignal | AfterSignal | CalendarSignal,
    Field(discriminator="kind"),
]


@dataclass
class Context:
    events: EventStore
    meta: MetaStore
    bucket: int
    # The site's location, for day length and the sun. None where it is not set.
    latitude: float | None = None
    longitude: float | None = None
    # The site's time zone. None uses the host's.
    zone: tzinfo | None = None


def current(spec: dict[str, Any], aliases: dict[str, str]) -> dict[str, Any]:
    """A signal with any renamed entity given its current id, so a hypothesis
    written before a rename still reads the whole history."""
    if not aliases:
        return spec
    out = dict(spec)
    if out.get("entity") in aliases:
        out["entity"] = aliases[out["entity"]]
    if isinstance(out.get("series"), str):
        out["series"] = current_id(out["series"], aliases)
    return out


def evaluate(spec: dict[str, Any], ctx: Context, lo: int, hi: int) -> tuple[np.ndarray, str]:
    """Evaluate a signal over buckets [lo, hi).

    Returns the values and their type: ``value`` (may hold NaN where unknown),
    ``count`` or ``bool``.
    """
    spec = current(spec, ctx.meta.aliases() if ctx.meta else {})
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

    if kind == "calendar":
        return _calendar(spec, ctx, lo, hi), "bool"

    raise ValueError(f"unknown signal kind {kind!r}")


def _calendar(spec: dict[str, Any], ctx: Context, lo: int, hi: int) -> np.ndarray:
    """Whether the calendar condition holds in each bucket, judged at the bucket's middle."""
    check_location(spec, ctx)
    half = ctx.bucket // 2
    utc = np.arange(lo, hi, dtype=np.int64) * ctx.bucket + half
    local = local_times(lo, hi, ctx.bucket, ctx.zone) + half
    out = np.ones(hi - lo, dtype=bool)
    if spec.get("months") is not None or spec.get("weekdays") is not None:
        days = local.astype("datetime64[s]").astype("datetime64[D]")
        if spec.get("months") is not None:
            month = days.astype("datetime64[M]").astype(np.int64) % 12 + 1
            out &= np.isin(month, spec["months"])
        if spec.get("weekdays") is not None:
            # 1970-01-01 was a Thursday, which is 3 counting Monday as 0.
            out &= np.isin((days.astype(np.int64) + 3) % 7, spec["weekdays"])
    if spec.get("hour_from") is not None:
        hour = (local % 86400) // 3600
        a, b = spec["hour_from"], spec["hour_to"]
        out &= (hour >= a) & (hour < b) if a < b else (hour >= a) | (hour < b)
    if spec.get("daylight_above") is not None or spec.get("daylight_below") is not None:
        hours = solar.day_length(utc, ctx.latitude)
        if spec.get("daylight_above") is not None:
            out &= hours > spec["daylight_above"]
        if spec.get("daylight_below") is not None:
            out &= hours < spec["daylight_below"]
    if spec.get("sun") is not None:
        up = solar.sun_up(utc, ctx.latitude, ctx.longitude)
        out &= up if spec["sun"] == "up" else ~up
    return out


# Reading signals from the daily summaries (design 4.8)


class TooFine(ValueError):
    """A signal that daily summaries cannot answer."""


def daily_refusal(spec: dict[str, Any], as_effect: bool) -> str | None:
    """Why a signal cannot be read from daily summaries, or None if it can.

    A condition is read as held at some point in the day, as it is on finer
    buckets. An effect that is on or off is read as having begun that day."""
    kind = spec["kind"]
    series = spec.get("series") or ""
    if kind in ("series", "exceeds") and not series.startswith(("reading:", "template:")):
        return f"{series} has no daily summary"
    if kind == "exceeds":
        if series.startswith("template:"):
            return "a limit on a log template's count needs its count per bucket, not per day"
        if as_effect:
            return (
                "when a reading begins to cross a limit is not kept by the day; test the series "
                "itself as the effect, or use windows shorter than a day"
            )
    if kind == "event":
        others = ("source", "entity", "event_kind", "contains")
        if spec.get("template_id") is None or any(spec.get(k) is not None for k in others):
            return "daily summaries count log lines by template only: give template_id alone"
    if kind == "calendar":
        if spec.get("hour_from") is not None:
            return "hours of the day are finer than a day; use windows shorter than a day"
        if spec.get("sun") is not None:
            return "the sun is up on every day; use day length, or windows shorter than a day"
    return None


def evaluate_daily(
    spec: dict[str, Any], ctx: Context, history: History, lo: int, hi: int, as_effect: bool = False
) -> tuple[np.ndarray, str]:
    """Evaluate a signal over local days [lo, hi) from the daily summaries, as
    :func:`evaluate` does over buckets. A day with no summary is unknown for a
    reading, zero for a count, and not held for a condition."""
    spec = current(spec, ctx.meta.aliases())
    why = daily_refusal(spec, as_effect)
    if why:
        raise TooFine(why)
    n = hi - lo
    kind = spec["kind"]

    if kind in ("series", "exceeds", "event"):
        series = f"template:{spec['template_id']}" if kind == "event" else spec["series"]
        rows = history.day_rows(series, lo, hi)
        if series.startswith("template:"):
            counts = np.zeros(n)
            for day, _, count, *_ in rows:
                counts[day - lo] = count
            return counts, "count"
        if kind == "series":
            means = np.full(n, np.nan)
            for day, _, count, total, *_ in rows:
                means[day - lo] = total / count
            return means, "value"
        out = np.zeros(n, dtype=bool)
        for day, _, _, _, low, high, _ in rows:
            if spec.get("above") is not None and high > spec["above"]:
                out[day - lo] = True
            if spec.get("below") is not None and low < spec["below"]:
                out[day - lo] = True
        return out, "bool"

    if kind == "state":
        wanted = {spec["state"]} if isinstance(spec["state"], str) else set(spec["state"])
        out = np.zeros(n, dtype=bool)
        for day, state, entered, _, _, _, seconds in history.day_rows(f"state:{spec['entity']}", lo, hi):
            if state in wanted and ((entered or 0) > 0 if as_effect else (seconds or 0) > 0):
                out[day - lo] = True
        return out, "bool"

    edges = history.day_starts(lo, hi)  # n + 1 values: each day's start, then the end

    if kind == "anomaly":
        out = np.zeros(n, dtype=bool)
        rows = ctx.meta.list_anomalies(
            series=spec.get("series"),
            entity=spec.get("entity"),
            since=datetime.fromtimestamp(int(edges[0]), tz=UTC).isoformat(),
            until=datetime.fromtimestamp(int(edges[-1]), tz=UTC).isoformat(),
            limit=100_000,
        )
        for a in rows:
            began = datetime.fromisoformat(a["start_time"]).timestamp()
            ended = datetime.fromisoformat(a["end_time"]).timestamp()
            first = int(np.searchsorted(edges, began, side="right")) - 1
            last = int(np.searchsorted(edges, ended, side="left")) - 1
            if as_effect:
                if 0 <= first < n:
                    out[first] = True
            else:
                out[max(first, 0) : max(last + 1, 0)] = True
        return out, "bool"

    if kind == "after":
        at = to_utc(datetime.fromisoformat(spec["time"]) if isinstance(spec["time"], str) else spec["time"])
        return edges[1:] > at.timestamp(), "bool"

    if kind == "calendar":
        check_location(spec, ctx)
        out = np.ones(n, dtype=bool)
        days = np.arange(lo, hi).astype("datetime64[D]")
        if spec.get("months") is not None:
            out &= np.isin(days.astype("datetime64[M]").astype(np.int64) % 12 + 1, spec["months"])
        if spec.get("weekdays") is not None:
            out &= np.isin((np.arange(lo, hi) + 3) % 7, spec["weekdays"])
        if spec.get("daylight_above") is not None or spec.get("daylight_below") is not None:
            hours = solar.day_length((edges[:-1] + edges[1:]) // 2, ctx.latitude)
            if spec.get("daylight_above") is not None:
                out &= hours > spec["daylight_above"]
            if spec.get("daylight_below") is not None:
                out &= hours < spec["daylight_below"]
        return out, "bool"

    raise ValueError(f"unknown signal kind {kind!r}")

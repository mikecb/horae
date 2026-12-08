"""Series: events aggregated onto a regular grid of time buckets."""

from __future__ import annotations

import time as _time
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np

from horae.store.events import EventStore

# A reading is carried forward this many buckets before the series counts as
# missing. Many sensors report only when their value changes.
MAX_FILL = 72


def bucket_time(b: int, bucket: int) -> datetime:
    return datetime.fromtimestamp(b * bucket, UTC)


def current_id(series_id: str, aliases: dict[str, str]) -> str:
    """A series id with a renamed entity given its current id: reading:<entity>
    and state:<entity> follow the entity's aliases."""
    kind, sep, entity = series_id.partition(":")
    if sep and kind in ("reading", "state") and entity in aliases:
        return f"{kind}:{aliases[entity]}"
    return series_id


def zone(name: str) -> tzinfo | None:
    """The time zone a site lives by: an IANA name, or "" for the host's own."""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown time zone {name!r}: give an IANA name such as Europe/London") from exc


def offsets(utc: np.ndarray, where: tzinfo | None) -> np.ndarray:
    """The UTC offset, in seconds, at each time in a zone (None: the host's)."""
    if where is None:
        return np.array([_time.localtime(int(t)).tm_gmtoff for t in utc], dtype=np.int64)
    return np.array(
        [int(datetime.fromtimestamp(int(t), where).utcoffset().total_seconds()) for t in utc], dtype=np.int64
    )


def local_times(b_lo: int, b_hi: int, bucket: int, where: tzinfo | None = None) -> np.ndarray:
    """Bucket start times as seconds since the epoch in the site's local zone
    (the host's if none is set), so that time-of-day patterns follow the clock
    people live by."""
    utc = np.arange(b_lo, b_hi, dtype=np.int64) * bucket
    # The UTC offset only changes at daylight-saving switches, so sample hourly.
    step = max(1, 3600 // bucket)
    return utc + np.repeat(offsets(utc[::step], where), step)[: len(utc)]


@dataclass
class Frame:
    """A block of series over buckets [b0, b0 + N)."""

    b0: int  # bucket number (event time // bucket) of column 0
    bucket: int  # seconds
    ids: list[str]
    values: np.ndarray  # [S, N]; NaN where a reading series has no data
    is_count: np.ndarray  # [S] bool; True for event-count series
    first: np.ndarray  # [S] column of the first observation

    @property
    def n(self) -> int:
        return self.values.shape[1]


def _fill_forward(values: np.ndarray, limit: int) -> np.ndarray:
    """Carry each row's last finite value forward for at most ``limit`` columns."""
    n = values.shape[1]
    cols = np.arange(n)
    last = np.where(np.isfinite(values), cols, -1)
    np.maximum.accumulate(last, axis=1, out=last)
    filled = np.take_along_axis(values, np.clip(last, 0, None), axis=1)
    filled[(last < 0) | (cols - last > limit)] = np.nan
    return filled


def load_frame(
    store: EventStore,
    b_start: int,
    b_end: int,
    bucket: int,
    *,
    only: str | None = None,
    min_template_events: int = 20,
) -> Frame:
    data = store.bucketed(
        bucket_time(b_start, bucket),
        bucket_time(b_end, bucket),
        bucket,
        only=only,
        min_template_events=min_template_events,
    )
    n = b_end - b_start
    ids, rows = np.unique(np.asarray(data["series"], dtype=object).astype(str), return_inverse=True)
    values = np.full((len(ids), n), np.nan)
    if len(ids):
        cols = np.asarray(data["b"], dtype=np.int64) - b_start
        values[rows, cols] = np.asarray(data["v"], dtype=float)
    observed = np.isfinite(values)
    first = np.where(observed.any(axis=1), observed.argmax(axis=1), n)
    is_count = np.array([i.startswith("template:") for i in ids], dtype=bool)
    # A bucket with no log lines is a count of zero; one with no reading is unknown.
    values[is_count] = np.nan_to_num(values[is_count], nan=0.0)
    if (~is_count).any():
        values[~is_count] = _fill_forward(values[~is_count], MAX_FILL)
    return Frame(b_start, bucket, list(ids), values, is_count, first)

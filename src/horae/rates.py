"""Rates: a drain or a fill judged on how fast it moves, and when it gets there.

Step 2 of the ecosystem model (design 4.10), for the first kind of behaviour.
A battery, a tank, a filter or a meter is not an envelope: its level is meant
to move. What can be wrong with it is that it moves faster or slower than it
does as a rule, and what is worth knowing ahead is when it reaches its limit.

This reads the stores and reports. It opens no anomaly and changes nothing
that detection or investigation does.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import numpy as np

from horae.place import RESET_FACTOR, SHAPE_BUCKET
from horae.series import load_frame
from horae.store.events import EventStore
from horae.store.meta import MetaStore

DAY = 86400 // SHAPE_BUCKET  # hours in a window
MIN_HOURS = 18  # known hour-to-hour steps for a day's rate to count
MIN_DAYS = 7  # earlier days before the latest can be judged against them
THRESHOLD = 6.0  # robust standard deviations from the usual daily rate
SPREAD_FLOOR = 0.1  # the spread is never taken as under this share of the usual rate
LIMIT_SPREAD = (
    0.25  # resets from levels more scattered than this, as a share of the range, are not at a limit
)
BAND = (10, 50, 90)  # percentiles of the daily rate behind the time to the limit


def steps(values: np.ndarray, behaviour: str) -> tuple[np.ndarray, np.ndarray]:
    """Hour-to-hour movement in the series' own direction, and where it reset.

    Movement is positive the way the series is meant to go: down for a drain,
    up for a fill. A reset (a jump back of at least RESET_FACTOR typical
    steps) is not movement, so its step is unknown. Returns the steps, one
    fewer than the values, and a mask of the steps that were resets."""
    x = np.asarray(values, dtype=float)
    d = np.diff(x) * (-1.0 if behaviour == "drain" else 1.0)
    forward = d[np.isfinite(d) & (d > 0)]
    if forward.size == 0:
        return d, np.zeros(d.shape, dtype=bool)
    resets = np.isfinite(d) & (d <= -RESET_FACTOR * float(np.median(forward)))
    d = d.copy()
    d[resets] = np.nan
    return d, resets


def daily(moved: np.ndarray) -> np.ndarray:
    """The movement in each whole day, counted back from the latest hour: the
    last entry is the latest day. A day with too few known steps is NaN; one
    with some missing is scaled up to the full day."""
    n = moved.size // DAY
    if n == 0:
        return np.empty(0)
    days = moved[moved.size - n * DAY :].reshape(n, DAY)
    known = np.isfinite(days).sum(axis=1)
    total = np.nansum(days, axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(known >= MIN_HOURS, total * DAY / np.maximum(known, 1), np.nan)


def limit(
    values: np.ndarray, resets: np.ndarray, behaviour: str, unit: str | None
) -> tuple[float | None, str]:
    """The level the series is heading for, and how that is known.

    A percentage runs to 0 or 100: where it runs out or is full, which is the
    event worth knowing ahead, whatever level it is usually put back at.
    Otherwise, the level it has been reset from before, if it was reset at
    least twice and from about the same level each time. One reset at the
    same hour every time is reset by the clock (a meter that starts again
    each day) and is heading for nothing."""
    if (unit or "").strip() == "%":
        return (0.0 if behaviour == "drain" else 100.0), "percentage"
    x = np.asarray(values, dtype=float)
    at = np.flatnonzero(resets)
    before = x[:-1][at]
    at, before = at[np.isfinite(before)], before[np.isfinite(before)]
    if before.size < 2:
        return None, "unknown"
    # Three or more resets, each a whole number of days after the last: the
    # clock does that, at the same hour every time. A tank that is refilled
    # when it runs low is refilled at whatever hour that happens to be.
    if at.size >= 3 and not (np.diff(at) % DAY).any():
        return None, "reset by the clock"
    centre = float(np.median(before))
    span = float(np.nanmax(x) - np.nanmin(x)) or 1.0
    if float(np.median(np.abs(before - centre))) / span > LIMIT_SPREAD:
        return None, "unknown"
    return centre, "resets"


def judge(values: np.ndarray, behaviour: str, unit: str | None = None) -> dict[str, Any]:
    """How one drain or fill stands: its usual rate, its rate over the latest
    day, whether that is out of the ordinary, and when it reaches its limit.

    ``status`` is "learning" until there are MIN_DAYS earlier days, then "ok",
    "fast" or "slow". Fast or slow means the latest day's movement is more
    than THRESHOLD robust standard deviations from the median of the earlier
    days. The time to the limit is the distance left divided by the 90th,
    50th and 10th percentile of the earlier days' rates: soonest, expected,
    latest. It is a band from what was seen, not a probability."""
    x = np.asarray(values, dtype=float)
    moved, resets = steps(x, behaviour)
    days = daily(moved)
    earlier = days[:-1][np.isfinite(days[:-1])] if days.size else np.empty(0)
    latest = float(days[-1]) if days.size and np.isfinite(days[-1]) else None
    finite = x[np.isfinite(x)]
    out: dict[str, Any] = {
        "status": "learning",
        "days": int(earlier.size),
        "resets": int(resets.sum()),
        "level": float(finite[-1]) if finite.size else None,
        "rate_now": latest,
        "rate_usual": None,
        "score": None,
        "limit": None,
        "limit_basis": "unknown",
        "hours_soonest": None,
        "hours_expected": None,
        "hours_latest": None,
    }
    if earlier.size < MIN_DAYS:
        return out
    usual = float(np.median(earlier))
    # The spread on each side is the wider of the robust one and the one its
    # own tail shows, so that a series with busy days every week (two in seven
    # sit past the 71st percentile) is not flagged on each of them.
    robust = 1.4826 * float(np.median(np.abs(earlier - usual)))
    floor = max(SPREAD_FLOOR * abs(usual), 1e-9)
    above = max(robust, float(np.percentile(earlier, 90) - usual) / 1.2816, floor)
    below = max(robust, float(usual - np.percentile(earlier, 10)) / 1.2816, floor)
    out["rate_usual"] = usual
    if latest is not None:
        score = (latest - usual) / (above if latest >= usual else below)
        out["score"] = round(float(score), 2)
        out["status"] = "fast" if score >= THRESHOLD else "slow" if score <= -THRESHOLD else "ok"
    else:
        out["status"] = "ok"
    level, basis = limit(x, resets, behaviour, unit)
    left = None
    if level is not None and out["level"] is not None:
        left = (out["level"] - level) if behaviour == "drain" else (level - out["level"])
    if left is not None and left <= 0 and basis == "resets":
        # It has gone past the level it was reset from and was not reset: that
        # level was no limit. Saying "there now" would be a false alarm.
        level, basis, left = None, "unknown", None
    out["limit"], out["limit_basis"] = level, basis
    if left is not None:
        fast, mid, slow = (float(np.percentile(earlier, 100 - p)) for p in BAND)
        for name, rate in (("hours_soonest", fast), ("hours_expected", mid), ("hours_latest", slow)):
            out[name] = 0.0 if left <= 0 else round(left / rate * 24, 1) if rate > 0 else None
    return out


class Rates:
    """Judges every drain and fill of one site."""

    def __init__(self, events: EventStore, meta: MetaStore, *, history_days: int = 28):
        self.events, self.meta, self.history_days = events, meta, history_days

    def survey(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """How each series placed as a drain or a fill stands. Reads only."""
        now = now or datetime.now(UTC)
        roles = {
            r["series"]: r
            for behaviour in ("drain", "fill")
            for r in self.meta.list_roles(behaviour=behaviour, limit=1_000_000)
        }
        if not roles:
            return []
        b_end = int(now.timestamp()) // SHAPE_BUCKET
        b_start = b_end - self.history_days * 86400 // SHAPE_BUCKET
        frame = load_frame(self.events, b_start, b_end, SHAPE_BUCKET)
        found = []
        for i, series in enumerate(frame.ids):
            role = roles.get(series)
            if role is None:
                continue
            found.append(
                {
                    "series": series,
                    "behaviour": role["behaviour"],
                    "unit": role["unit"],
                    **judge(frame.values[i], role["behaviour"], role["unit"]),
                }
            )
        return found

    def store(self, found: list[dict[str, Any]], now: datetime | None = None) -> dict[str, int]:
        """Keep the latest judgement of each series, and drop those of series
        that are no longer a drain or a fill."""
        now = now or datetime.now(UTC)
        self.meta.replace_rates(found, now.isoformat())
        out = {"series": len(found)}
        for row in found:
            if row["status"] in ("fast", "slow"):
                out[row["status"]] = out.get(row["status"], 0) + 1
        return out

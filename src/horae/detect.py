"""Anomaly detection: score each series against its forecast and track runs
of observations that fall outside it."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any

import numpy as np

from horae.forecast.base import Forecaster
from horae.forecast.baseline import SeasonalBaseline, _resolution
from horae.series import Frame, bucket_time, load_frame, local_times
from horae.store import EventStore, MetaStore

log = logging.getLogger(__name__)

# A series is scored once it has this many buckets of history.
MIN_HISTORY = 288

# Measures how far a series' readings routinely jump, to widen a learned
# forecaster's interval for a series that switches between levels.
_SWITCHING = SeasonalBaseline()


@dataclass
class DetectConfig:
    bucket: int = 300
    horizon: int = 12
    history_days: int = 28
    threshold: float = 4.0
    min_buckets: int = 3
    gap: int = 2  # quiet buckets tolerated inside one anomaly
    zone: tzinfo | None = None  # the site's time zone; None uses the host's

    @property
    def history_buckets(self) -> int:
        return self.history_days * 86400 // self.bucket

    @property
    def ahead(self) -> int:
        """Buckets each forecast is made for: its own horizon, and far enough
        past it to finish judging a run that began just before the next one."""
        return self.horizon + self.min_buckets - 1


@dataclass
class OriginForecast:
    """Forecasts for buckets [origin, origin + horizon), made only from data before origin.

    The arrays run a little past the horizon (``DetectConfig.ahead``). Those
    last columns are used only by ``feed`` for a run that began under this
    forecast and has not opened when the next one takes over.
    """

    origin: int  # bucket number
    ids: list[str]
    median: np.ndarray  # [S, A]
    scale: np.ndarray  # [S, A] standard deviation used for scoring
    model: str
    horizon: int  # buckets this is the forecast of record for; A >= horizon


def scored(frame: Frame, origin: int, cfg: DetectConfig) -> np.ndarray:
    """Whether each series has enough history before ``origin`` to be forecast
    and scored. [S] bool"""
    col = origin - frame.b0
    if col <= 0:
        return np.zeros(len(frame.ids), dtype=bool)
    history = frame.values[:, max(0, col - cfg.history_buckets) : col]
    return (col - frame.first >= MIN_HISTORY) & (np.isfinite(history).sum(axis=1) >= MIN_HISTORY // 2)


def forecast_origin(
    frame: Frame, origin: int, forecaster: Forecaster, cfg: DetectConfig
) -> OriginForecast | None:
    """Forecast every series that has enough history before ``origin``."""
    col = origin - frame.b0
    lo = max(0, col - cfg.history_buckets)
    if col <= 0:
        return None
    rows = np.flatnonzero(scored(frame, origin, cfg))
    if not len(rows):
        return None
    history = frame.values[rows, lo:col]
    times = local_times(frame.b0 + lo, origin + cfg.ahead, frame.bucket, cfg.zone)
    fc = forecaster.forecast(history, times, cfg.ahead, frame.bucket)

    median = fc.median.copy()
    counts = frame.is_count[rows]
    median[counts] = np.clip(median[counts], 0, None)
    # Floor the spread so a flat series does not make every wobble infinite:
    # counts get Poisson noise, readings get the sensor's resolution.
    floor = np.empty_like(median)
    floor[counts] = np.sqrt(np.maximum(median[counts], 1.0))
    for i in np.flatnonzero(~counts):
        floor[i] = _resolution(history[i])
    scale = np.maximum(fc.scale, floor)
    if fc.model != SeasonalBaseline.name:
        # A learned model's interval comes from the recent past, so for a
        # series that switches between levels it is narrow at whichever level
        # it is on, and every switch would score as an anomaly. Hold it to
        # the spread those switches need, as the baseline holds itself.
        switching = _SWITCHING.switching_spread(history, times, cfg.horizon, frame.bucket)
        scale = np.maximum(scale, switching[:, None])
    scale = np.maximum(scale, 1e-9)
    return OriginForecast(origin, [frame.ids[r] for r in rows], median, scale, fc.model, cfg.horizon)


@dataclass
class Run:
    series: str
    start: int  # first bucket beyond the threshold
    last: int  # latest bucket beyond the threshold
    count: int
    peak_z: float
    peak_bucket: int
    peak_observed: float
    peak_expected: float
    model: str
    quiet: int = 0
    id: int | None = None  # set once the run is long enough to be an anomaly
    opened: bool = False

    def record(self, bucket: int, *, status: str, origin: str) -> dict[str, Any]:
        prefix, _, rest = self.series.partition(":")
        return {
            "series": self.series,
            "entity": rest if prefix == "reading" else None,
            "template_id": int(rest) if prefix == "template" and rest.isdigit() else None,
            "start_time": bucket_time(self.start, bucket).isoformat(),
            "end_time": bucket_time(self.last + 1, bucket).isoformat(),
            "status": status,
            "direction": "high" if self.peak_z > 0 else "low",
            "peak_score": round(abs(self.peak_z), 3),
            "peak_time": bucket_time(self.peak_bucket, bucket).isoformat(),
            "peak_observed": self.peak_observed,
            "peak_expected": self.peak_expected,
            "model": self.model,
            "origin": origin,
        }


class RunTracker:
    """Turns per-bucket scores into anomalies.

    An anomaly opens after ``min_buckets`` consecutive buckets beyond the
    threshold and closes after more than ``gap`` buckets back inside it.
    """

    def __init__(self, cfg: DetectConfig):
        self.cfg = cfg
        self.runs: dict[str, Run] = {}

    def feed(
        self, series: str, bucket: int, z: float, observed: float, expected: float, model: str
    ) -> tuple[str, Run] | None:
        """Returns ("open" | "update" | "close", run) when an anomaly changes."""
        run = self.runs.get(series)
        exceeds = np.isfinite(z) and abs(z) >= self.cfg.threshold
        if exceeds:
            if run is None:
                run = self.runs[series] = Run(series, bucket, bucket, 1, z, bucket, observed, expected, model)
            else:
                run.last, run.count, run.quiet = bucket, run.count + 1, 0
                if abs(z) > abs(run.peak_z):
                    run.peak_z, run.peak_bucket = z, bucket
                    run.peak_observed, run.peak_expected = observed, expected
            if run.opened:
                return "update", run
            if run.count >= self.cfg.min_buckets:
                run.opened = True
                return "open", run
            return None
        if run is None:
            return None
        run.quiet += 1
        if run.opened and run.quiet > self.cfg.gap:
            del self.runs[series]
            return "close", run
        if not run.opened:
            # A run that never became an anomaly does not survive a break.
            del self.runs[series]
        return None

    def active(self) -> set[str]:
        return set(self.runs)


def score(
    frame: Frame, forecast: OriginForecast, lo: int, hi: int
) -> Iterator[tuple[int, np.ndarray, np.ndarray, np.ndarray]]:
    """For each bucket in [lo, hi) covered by ``forecast``, yield the bucket and,
    aligned with ``forecast.ids``, the z-scores, observations and expectations."""
    index = {sid: i for i, sid in enumerate(frame.ids)}
    rows = np.array([index.get(sid, -1) for sid in forecast.ids])
    present = rows >= 0
    for b in range(max(lo, forecast.origin), min(hi, forecast.origin + forecast.horizon)):
        col, step = b - frame.b0, b - forecast.origin
        observed = np.full(len(rows), np.nan)
        observed[present] = frame.values[rows[present], col]
        expected = forecast.median[:, step]
        yield b, (observed - expected) / forecast.scale[:, step], observed, expected


def feed(
    tracker: RunTracker,
    frame: Frame,
    forecast: OriginForecast,
    previous: OriginForecast | None,
    b: int,
    z: np.ndarray,
    observed: np.ndarray,
    expected: np.ndarray,
) -> Iterator[tuple[str, Run]]:
    """Give the tracker bucket ``b`` as ``score`` yielded it, and yield each
    anomaly that changes.

    A run that began under the previous forecast and has not opened yet is
    judged by that forecast until it opens or breaks. The new forecast was
    made from history that already holds the run's first buckets, and a
    forecaster that follows the recent level would call the rest of a shift
    ordinary: one that began in the last ``min_buckets - 1`` buckets of an
    hour would never be seen.
    """
    threshold = tracker.cfg.threshold
    active = tracker.active()
    for i in np.flatnonzero(np.abs(z) >= threshold):
        active.add(forecast.ids[i])
    position = {sid: i for i, sid in enumerate(forecast.ids)}
    held: dict[str, tuple[float, float, float]] = {}
    step = b - previous.origin if previous is not None else -1
    if previous is not None and previous.origin + previous.horizon == forecast.origin:
        pending = [r.series for r in tracker.runs.values() if not r.opened and r.start < forecast.origin]
        if pending and step < previous.median.shape[1]:
            before = {sid: i for i, sid in enumerate(previous.ids)}
            row = {sid: i for i, sid in enumerate(frame.ids)}
            for sid in pending:
                if sid in before and sid in row:
                    i = before[sid]
                    seen = float(frame.values[row[sid], b - frame.b0])
                    mid = float(previous.median[i, step])
                    held[sid] = ((seen - mid) / float(previous.scale[i, step]), seen, mid)
    for sid in active:
        i = position.get(sid)
        if sid in held:
            values = held[sid]
        elif i is not None:
            values = (float(z[i]), float(observed[i]), float(expected[i]))
        else:
            # A series with no forecast this hour counts as quiet.
            values = (float("nan"),) * 3
        change = tracker.feed(sid, b, *values, forecast.model)
        if change:
            yield change


class Detector:
    """Scores newly completed buckets and keeps anomaly records up to date."""

    SETTLE = 60  # seconds after a bucket ends before it is scored, for late events
    MAX_CATCH_UP = 288  # buckets re-scored after downtime; beyond this, start afresh

    def __init__(self, events: EventStore, meta: MetaStore, forecaster: Forecaster, cfg: DetectConfig):
        self.events = events
        self.meta = meta
        self.forecaster = forecaster
        self.cfg = cfg
        self.tracker = RunTracker(cfg)
        self._forecast: OriginForecast | None = None
        self._previous: OriginForecast | None = None
        self._lock = threading.Lock()
        # Called with the anomaly id when one opens. May be called from any thread.
        self.on_open: Callable[[int], None] | None = None
        self.status: dict[str, Any] = {
            "last_run": None,
            "scored_until": None,
            "series": 0,
            "model": None,
            "error": None,
        }
        self._resume()

    def _resume(self) -> None:
        """Pick up anomalies left open by an earlier run."""
        for a in self.meta.list_anomalies(status="open", origin="live", limit=10_000):
            start = int(datetime.fromisoformat(a["start_time"]).timestamp()) // self.cfg.bucket
            last = int(datetime.fromisoformat(a["end_time"]).timestamp()) // self.cfg.bucket - 1
            peak = int(datetime.fromisoformat(a["peak_time"]).timestamp()) // self.cfg.bucket
            sign = 1.0 if a["direction"] == "high" else -1.0
            self.tracker.runs[a["series"]] = Run(
                a["series"],
                start,
                last,
                self.cfg.min_buckets,
                sign * a["peak_score"],
                peak,
                a["peak_observed"],
                a["peak_expected"],
                a["model"],
                id=a["id"],
                opened=True,
            )

    def _close_all(self) -> None:
        for run in self.tracker.runs.values():
            if run.id is not None:
                self.meta.update_anomaly(run.id, {"status": "closed"})
        self.tracker.runs.clear()

    def tick(self, now: datetime | None = None) -> int:
        """Score every completed bucket not yet scored. Returns how many were scored."""
        with self._lock:
            try:
                scored = self._tick(now or datetime.now(UTC))
                self.status["error"] = None
                return scored
            except Exception as exc:
                self.status["error"] = f"{type(exc).__name__}: {exc}"
                raise

    def _tick(self, now: datetime) -> int:
        cfg = self.cfg
        end = int(now.timestamp() - self.SETTLE) // cfg.bucket  # exclusive
        stored = self.meta.get_value("scored_until")
        start = int(stored) if stored is not None else end - 1
        if start < end - self.MAX_CATCH_UP:
            # Too long a gap to say what happened in between.
            self._close_all()
            start = end - 1
        if start >= end:
            return 0

        frame = load_frame(self.events, end - cfg.history_buckets, end, cfg.bucket)
        for origin in range(start - start % cfg.horizon, end, cfg.horizon):
            if self._forecast is None or self._forecast.origin != origin:
                self._previous = self._forecast
                self._forecast = forecast_origin(frame, origin, self.forecaster, cfg)
            if self._forecast is None:
                continue
            forecast = self._forecast
            for b, z, observed, expected in score(frame, forecast, start, end):
                for change in feed(self.tracker, frame, forecast, self._previous, b, z, observed, expected):
                    self._apply(*change)
            self.status["series"] = len(forecast.ids)
            self.status["model"] = forecast.model

        self.meta.set_value("scored_until", str(end))
        self.status["last_run"] = now
        self.status["scored_until"] = bucket_time(end, cfg.bucket)
        return end - start

    def _apply(self, change: str, run: Run) -> None:
        if change == "open":
            run.id = self.meta.insert_anomaly(run.record(self.cfg.bucket, status="open", origin="live"))
            log.info("anomaly %d opened on %s", run.id, run.series)
            if self.on_open:
                self.on_open(run.id)
        else:
            status = "closed" if change == "close" else "open"
            self.meta.update_anomaly(run.id, run.record(self.cfg.bucket, status=status, origin="live"))

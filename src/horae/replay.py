"""Replay harness: run detection over stored history, optionally with
injected faults so that detection can be measured against known answers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
from typing import Any

import numpy as np

from horae.detect import (
    _SWITCHING,
    DetectConfig,
    RunTracker,
    feed,
    forecast_origin,
    score,
)
from horae.detect import scored as is_scored
from horae.forecast.base import Forecaster
from horae.forecast.baseline import _resolution
from horae.series import Frame, bucket_time, load_frame, local_times
from horae.store import EventStore, MetaStore

MAX_ANOMALIES_IN_REPORT = 500
MAX_FAULTS_IN_REPORT = 5000


@dataclass
class Injection:
    per_series: int = 3  # faults added to each series
    magnitude: float = 5.0  # shift, in spreads of the series (see _spreads)
    duration: int = 12  # buckets
    seed: int = 0


@dataclass
class Fault:
    series: str
    start: int  # bucket
    end: int  # bucket, exclusive
    shift: float


def _spreads(frame: Frame, lo: int, hi: int, cfg: DetectConfig) -> np.ndarray:
    """What one unit of an injected fault's magnitude is for each series: its
    robust spread over [lo, hi), and never less than the spread detection
    itself gives it. A shift below that is noise by detection's own rule, so
    missing it says nothing about detection. Zero for a series that does not
    move at all. [S]"""
    a, b = lo - frame.b0, hi - frame.b0
    window = frame.values[:, a:b]
    spread = np.zeros(len(frame.ids))
    level = np.zeros(len(frame.ids))
    for row in range(len(frame.ids)):
        finite = window[row][np.isfinite(window[row])]
        if len(finite) < 2:
            continue
        level[row] = np.median(finite)
        spread[row] = 1.4826 * np.median(np.abs(finite - level[row])) or float(np.std(finite))
    counts = frame.is_count
    # The floors forecast_origin applies: Poisson noise for a count, and for a
    # reading the sensor's resolution and the spread its switches need.
    floor = np.zeros(len(frame.ids))
    floor[counts] = np.sqrt(np.maximum(level[counts], 1.0))
    readings = np.flatnonzero(~counts)
    if len(readings) and a > 0:
        history = frame.values[readings, :a]
        times = local_times(frame.b0, lo + cfg.horizon, frame.bucket, cfg.zone)
        floor[readings] = _SWITCHING.switching_spread(history, times, cfg.horizon, frame.bucket)
    for row in readings:
        floor[row] = max(floor[row], _resolution(frame.values[row]))
    # A reading that never changes has no resolution to speak of and no spread:
    # nothing says what size of shift would be a fault on it.
    return np.where(counts | (spread > 0), np.maximum(spread, floor), 0.0)


def _inject(
    frame: Frame, lo: int, hi: int, spec: Injection, cfg: DetectConfig
) -> tuple[list[Fault], dict[str, int]]:
    """Add faults to ``frame`` in [lo, hi) and return them, with how many
    series got none and why.

    A fault goes only where detection could see it: on buckets that hold data,
    in an hour for which the series is forecast and scored.
    """
    rng = np.random.default_rng(spec.seed)
    faults: list[Fault] = []
    without = {"flat": 0, "nowhere_to_put_one": 0}
    a, b = lo - frame.b0, hi - frame.b0
    if b - a <= spec.duration:
        return faults, without
    spread = _spreads(frame, lo, hi, cfg)
    # Where a fault may start: all its buckets hold data ...
    gaps = np.concatenate(
        [np.zeros((len(frame.ids), 1)), np.cumsum(~np.isfinite(frame.values), axis=1)], axis=1
    )
    starts = np.arange(a, b - spec.duration)
    on_data = gaps[:, starts + spec.duration] == gaps[:, starts]
    # ... and the series is scored in the hour it starts in.
    hours = (frame.b0 + starts) // cfg.horizon
    for hour in np.unique(hours):
        on_data[:, hours == hour] &= is_scored(frame, int(hour) * cfg.horizon, cfg)[:, None]
    for row, sid in enumerate(frame.ids):
        if not spread[row] > 0:
            without["flat"] += 1
            continue
        places = starts[on_data[row]]
        if not len(places):
            without["nowhere_to_put_one"] += 1
            continue
        taken: list[int] = []
        for _ in range(spec.per_series):
            start = int(rng.choice(places))
            if any(abs(start - t) < 4 * spec.duration for t in taken):
                continue  # keep faults far enough apart to tell them apart
            taken.append(start)
            # Counts cannot go below zero, so their faults are always bursts.
            sign = 1.0 if frame.is_count[row] or rng.random() < 0.5 else -1.0
            shift = sign * spec.magnitude * spread[row]
            if frame.is_count[row]:
                shift = float(np.ceil(shift))
            frame.values[row, start : start + spec.duration] += shift
            faults.append(Fault(sid, frame.b0 + start, frame.b0 + start + spec.duration, shift))
    return faults, without


def run_replay(
    events: EventStore,
    meta: MetaStore | None,
    forecaster: Forecaster,
    cfg: DetectConfig,
    *,
    since: datetime,
    until: datetime,
    series: str | None = None,
    inject: Injection | None = None,
    record: bool = False,
    progress: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Detect anomalies in [since, until) exactly as live detection would have.

    ``series`` is a glob over series ids. With ``inject``, faults are added to
    an in-memory copy of the data and the report says how many were found.
    With ``record``, the anomalies found are stored with origin "replay".
    """
    if record and inject:
        raise ValueError("anomalies from injected faults cannot be recorded")
    lo = int(since.timestamp()) // cfg.bucket
    hi = int(until.timestamp()) // cfg.bucket
    if hi <= lo:
        raise ValueError("until must be after since")

    frame = load_frame(events, lo - cfg.history_buckets, hi, cfg.bucket)
    if series:
        keep = [i for i, sid in enumerate(frame.ids) if fnmatchcase(sid, series)]
        frame = Frame(
            frame.b0,
            frame.bucket,
            [frame.ids[i] for i in keep],
            frame.values[keep],
            frame.is_count[keep],
            frame.first[keep],
        )
    faults, without = _inject(frame, lo, hi, inject, cfg) if inject else ([], {})

    tracker = RunTracker(cfg)
    found: list[dict[str, Any]] = []
    scored: set[str] = set()
    models: set[str] = set()
    series_buckets = 0
    origins = range(lo - lo % cfg.horizon, hi, cfg.horizon)
    previous = None
    for n, origin in enumerate(origins):
        forecast = forecast_origin(frame, origin, forecaster, cfg)
        if progress:
            progress((n + 1) / len(origins))
        if forecast is None:
            continue
        models.add(forecast.model)
        scored.update(forecast.ids)
        for b, z, observed, expected in score(frame, forecast, lo, hi):
            series_buckets += len(forecast.ids)
            for change, run in feed(tracker, frame, forecast, previous, b, z, observed, expected):
                if change == "close":
                    found.append(run.record(cfg.bucket, status="closed", origin="replay"))
        previous = forecast
    # Anomalies still running at the end of the range.
    found += [
        run.record(cfg.bucket, status="open", origin="replay") for run in tracker.runs.values() if run.opened
    ]
    found.sort(key=lambda a: a["start_time"])

    report: dict[str, Any] = {
        "since": bucket_time(lo, cfg.bucket),
        "until": bucket_time(hi, cfg.bucket),
        "models": sorted(models),
        "series_scored": len(scored),
        "series_days": round(series_buckets * cfg.bucket / 86400, 2),
        "anomalies": len(found),
        "recorded": False,
    }
    if inject:
        report["injection"] = _evaluate(found, faults, cfg, report["series_days"])
        report["injection"]["series_without_faults"] = without
    if record and meta is not None:
        meta.replace_replay_anomalies(scored, report["since"].isoformat(), report["until"].isoformat(), found)
        report["recorded"] = True
    report["anomaly_list"] = found[:MAX_ANOMALIES_IN_REPORT]
    if inject:
        report["fault_list"] = report["injection"].pop("fault_list")[:MAX_FAULTS_IN_REPORT]
    return report


def _evaluate(
    found: list[dict[str, Any]], faults: list[Fault], cfg: DetectConfig, series_days: float
) -> dict[str, Any]:
    """Match anomalies to injected faults. Anomalies that match no fault are
    counted separately: some are false alarms, some are real events in the data."""
    spans: dict[str, list[tuple[int, int]]] = {}
    for a in found:
        start = int(datetime.fromisoformat(a["start_time"]).timestamp()) // cfg.bucket
        end = int(datetime.fromisoformat(a["end_time"]).timestamp()) // cfg.bucket
        spans.setdefault(a["series"], []).append((start, end))
    matched: set[tuple[str, int]] = set()
    delays: list[int] = []
    listed: list[dict[str, Any]] = []
    kinds: dict[str, list[int]] = {}
    for f in faults:
        hits = [(s, e) for s, e in spans.get(f.series, []) if s < f.end + cfg.gap and e > f.start]
        delay = None
        if hits:
            first = min(hits)
            # An anomaly is known once it has run for min_buckets.
            delay = max(first[0], f.start) + cfg.min_buckets - f.start
            delays.append(delay)
            matched.update((f.series, s) for s, _ in hits)
        tally = kinds.setdefault("count" if f.series.startswith("template:") else "reading", [0, 0])
        tally[0] += 1
        tally[1] += bool(hits)
        listed.append(
            {
                "series": f.series,
                "start_time": bucket_time(f.start, cfg.bucket).isoformat(),
                "shift": f.shift,
                # Where in the forecast's hour the fault began.
                "bucket_of_hour": f.start % cfg.horizon,
                "detected": bool(hits),
                "delay_seconds": delay * cfg.bucket if delay is not None else None,
            }
        )
    other = sum(1 for sid, ss in spans.items() for s, _ in ss if (sid, s) not in matched)
    return {
        "faults": len(faults),
        "detected": len(delays),
        "recall": round(len(delays) / len(faults), 3) if faults else None,
        "median_delay_seconds": int(np.median(delays)) * cfg.bucket if delays else None,
        "by_kind": {
            kind: {"faults": n, "detected": hit, "recall": round(hit / n, 3)}
            for kind, (n, hit) in sorted(kinds.items())
        },
        "other_anomalies": other,
        "other_anomalies_per_series_day": round(other / series_days, 4) if series_days else None,
        "fault_list": listed,
    }

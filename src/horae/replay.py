"""Replay harness: run detection over stored history, optionally with
injected faults so that detection can be measured against known answers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
from typing import Any

import numpy as np

from horae.detect import DetectConfig, RunTracker, forecast_origin, score
from horae.forecast.base import Forecaster
from horae.series import Frame, bucket_time, load_frame
from horae.store import EventStore, MetaStore

MAX_ANOMALIES_IN_REPORT = 500


@dataclass
class Injection:
    per_series: int = 3  # faults added to each series
    magnitude: float = 5.0  # shift, in robust standard deviations of the series
    duration: int = 12  # buckets
    seed: int = 0


@dataclass
class Fault:
    series: str
    start: int  # bucket
    end: int  # bucket, exclusive
    shift: float


def _inject(frame: Frame, lo: int, hi: int, spec: Injection) -> list[Fault]:
    rng = np.random.default_rng(spec.seed)
    faults: list[Fault] = []
    a, b = lo - frame.b0, hi - frame.b0
    if b - a <= spec.duration:
        return faults
    for row, sid in enumerate(frame.ids):
        window = frame.values[row, a:b]
        finite = window[np.isfinite(window)]
        if len(finite) < 2:
            continue
        spread = 1.4826 * np.median(np.abs(finite - np.median(finite))) or float(np.std(finite))
        if not spread > 0:
            continue
        taken: list[int] = []
        for _ in range(spec.per_series):
            start = int(rng.integers(a, b - spec.duration))
            if any(abs(start - t) < 4 * spec.duration for t in taken):
                continue  # keep faults far enough apart to tell them apart
            taken.append(start)
            # Counts cannot go below zero, so their faults are always bursts.
            sign = 1.0 if frame.is_count[row] or rng.random() < 0.5 else -1.0
            shift = sign * spec.magnitude * spread
            if frame.is_count[row]:
                shift = float(np.ceil(shift))
            frame.values[row, start : start + spec.duration] += shift
            faults.append(Fault(sid, frame.b0 + start, frame.b0 + start + spec.duration, shift))
    return faults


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
    faults = _inject(frame, lo, hi, inject) if inject else []

    tracker = RunTracker(cfg)
    found: list[dict[str, Any]] = []
    scored: set[str] = set()
    models: set[str] = set()
    series_buckets = 0
    origins = range(lo - lo % cfg.horizon, hi, cfg.horizon)
    for n, origin in enumerate(origins):
        forecast = forecast_origin(frame, origin, forecaster, cfg)
        if progress:
            progress((n + 1) / len(origins))
        if forecast is None:
            continue
        models.add(forecast.model)
        scored.update(forecast.ids)
        position = {sid: i for i, sid in enumerate(forecast.ids)}
        for b, z, observed, expected in score(frame, forecast, lo, hi):
            series_buckets += len(forecast.ids)
            active = tracker.active()
            for i in np.flatnonzero(np.abs(z) >= cfg.threshold):
                active.add(forecast.ids[i])
            for sid in active:
                i = position.get(sid)
                values = (z[i], observed[i], expected[i]) if i is not None else (np.nan,) * 3
                change = tracker.feed(sid, b, *map(float, values), forecast.model)
                if change and change[0] == "close":
                    found.append(change[1].record(cfg.bucket, status="closed", origin="replay"))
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
    if record and meta is not None:
        meta.replace_replay_anomalies(scored, report["since"].isoformat(), report["until"].isoformat(), found)
        report["recorded"] = True
    report["anomaly_list"] = found[:MAX_ANOMALIES_IN_REPORT]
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
    for f in faults:
        hits = [(s, e) for s, e in spans.get(f.series, []) if s < f.end + cfg.gap and e > f.start]
        if hits:
            first = min(hits)
            # An anomaly is known once it has run for min_buckets.
            delays.append(max(first[0], f.start) + cfg.min_buckets - f.start)
            matched.update((f.series, s) for s, _ in hits)
    other = sum(1 for sid, ss in spans.items() for s, _ in ss if (sid, s) not in matched)
    return {
        "faults": len(faults),
        "detected": len(delays),
        "recall": round(len(delays) / len(faults), 3) if faults else None,
        "median_delay_seconds": int(np.median(delays)) * cfg.bucket if delays else None,
        "other_anomalies": other,
        "other_anomalies_per_series_day": round(other / series_days, 4) if series_days else None,
    }

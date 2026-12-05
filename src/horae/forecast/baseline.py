"""Seasonal baseline: a time-of-day profile plus the recent level.

It is the fallback when no forecast server is reachable, and the benchmark a
learned model has to beat to justify its cost.
"""

from __future__ import annotations

import warnings

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from horae.forecast.base import Forecast

_NORMAL_Q90 = 1.2816
_MAD_TO_SIGMA = 1.4826
TAIL = 0.95  # share of past errors the spread must account for
_NORMAL_TAIL = 1.96  # a normal distribution's 95% two-sided point, in standard deviations
# A series switches between levels when at least SWITCHING_SHARE of its
# bucket-to-bucket changes are jumps of more than JUMP times their usual size.
# Normal noise almost never makes such a jump (eight standard deviations).
JUMP = 8.0
SWITCHING_SHARE = 0.01


def _resolution(y: np.ndarray) -> float:
    """Smallest step between distinct values: how finely a sensor reports."""
    distinct = np.unique(y[np.isfinite(y)])
    return float(np.diff(distinct).min()) if len(distinct) > 1 else 0.0


class SeasonalBaseline:
    name = "baseline"

    def __init__(self, level_window: int = 72, samples: int = 256, chunk: int = 64, min_slot: int = 48):
        self.level_window = level_window  # buckets used to estimate the recent level
        self.samples = samples  # past forecasts sampled to estimate the error spread
        self.chunk = chunk  # series processed at once, to bound memory
        self.min_slot = min_slot  # observations a weekday or weekend hour needs to be used

    def forecast(self, histories: np.ndarray, times: np.ndarray, horizon: int, bucket: int) -> Forecast:
        parts = [
            self._forecast(histories[i : i + self.chunk], times, horizon, bucket)
            for i in range(0, len(histories), self.chunk)
        ]
        if not parts:
            empty = np.empty((0, horizon))
            return Forecast(empty, empty, empty, self.name)
        median, sigma = (np.concatenate(x) for x in zip(*parts))
        spread = _NORMAL_Q90 * sigma[:, None]
        return Forecast(median, median - spread, median + spread, self.name)

    def switching_spread(
        self, histories: np.ndarray, times: np.ndarray, horizon: int, bucket: int
    ) -> np.ndarray:
        """For each series that switches between levels, the spread this
        baseline gives it, which covers its switches; zero for the others. [S]

        A learned forecaster's interval is drawn from the recent past and is
        narrow for such a series at whichever level it is on, so it is held to
        at least this. A series that moves smoothly gets nothing, so a learned
        model keeps whatever sensitivity it has there.
        """
        out = np.zeros(len(histories))
        for i in range(0, len(histories), self.chunk):
            y = histories[i : i + self.chunk]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN slices are expected
                switching = self._switches(y)
                if not switching.any():
                    continue
                _, residual = self._fit(y, times, bucket)
                spread = self._error_spread(residual, horizon)
            out[i : i + self.chunk] = np.where(switching, spread, 0.0)
        return out

    @staticmethod
    def _switches(y: np.ndarray) -> np.ndarray:
        """Whether each series often jumps between consecutive buckets by far
        more than its usual change. [S] bool"""
        step = np.diff(y, axis=1)
        # Most sensors report only when their value changes, so most buckets
        # repeat the last reading. The usual change is the usual size of the
        # changes there are, and never less than one step of the sensor's
        # resolution (whole degrees, say).
        moved = np.where(step != 0, np.abs(step), np.nan)
        usual = np.nan_to_num(np.nanmedian(moved, axis=1))
        resolution = np.array([_resolution(row) for row in y])
        jumps = np.abs(step) > JUMP * np.fmax(usual, resolution)[:, None]
        seen = np.isfinite(step).sum(axis=1)
        share = np.where(np.isfinite(step), jumps, False).sum(axis=1) / np.maximum(seen, 1)
        return share >= SWITCHING_SHARE

    def _forecast(self, y: np.ndarray, times: np.ndarray, horizon: int, bucket: int):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN slices are expected
            expected, residual = self._fit(y, times, bucket)
            w = min(self.level_window, y.shape[1])
            level = np.nan_to_num(np.nanmedian(residual[:, -w:], axis=1))
            median = expected[:, y.shape[1] :] + level[:, None]
            sigma = self._error_spread(residual, horizon)
        return median, sigma

    def _fit(self, y: np.ndarray, times: np.ndarray, bucket: int) -> tuple[np.ndarray, np.ndarray]:
        """The time-of-day expectation over history and horizon, and the history's
        residual from it."""
        length = y.shape[1]
        hour = (times % 86400) // 3600
        weekend = ((times // 86400 + 3) % 7) >= 5  # the epoch began on a Thursday
        slot = hour + 24 * weekend  # weekday and weekend hours apart
        past = slot[:length]
        past_hour = hour[:length]

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN slices are expected
            # The profile is the shape of a day: what each hour adds to that
            # day's average. Taking each day's average out first keeps slow
            # drift from being mistaken for a time-of-day or weekend pattern.
            shape = y - self._daily_mean(y, 86400 // bucket)
            # A slot with too little data falls back to a coarser profile:
            # day-type and hour, then hour alone, then no pattern at all.
            hourly = np.zeros((len(y), 24))
            for h in np.unique(past_hour):
                hourly[:, h] = np.nan_to_num(np.nanmedian(shape[:, past_hour == h], axis=1))
            profile = np.tile(hourly, 2)
            for k in np.unique(past):
                block = shape[:, past == k]
                enough = np.isfinite(block).sum(axis=1) >= self.min_slot
                profile[:, k] = np.where(enough, np.nanmedian(block, axis=1), profile[:, k])

            expected = self._interpolate(profile, times, weekend)
        return expected, y - expected[:, :length]

    @staticmethod
    def _daily_mean(y: np.ndarray, day: int) -> np.ndarray:
        """Mean of the day centred on each point; NaN where under 80% of that day has data."""
        length = y.shape[1]
        zero = np.zeros((len(y), 1))
        total = np.concatenate([zero, np.cumsum(np.nan_to_num(y), axis=1)], axis=1)
        count = np.concatenate([zero, np.cumsum(np.isfinite(y), axis=1)], axis=1)
        lo = np.clip(np.arange(length) - day // 2, 0, length)
        hi = np.clip(np.arange(length) + day - day // 2, 0, length)
        n = count[:, hi] - count[:, lo]
        return np.where(n >= 0.8 * day, (total[:, hi] - total[:, lo]) / np.maximum(n, 1), np.nan)

    @staticmethod
    def _interpolate(profile: np.ndarray, times: np.ndarray, weekend: np.ndarray) -> np.ndarray:
        """Read the hourly profile at each time, blending neighbouring hours so
        the expectation is a smooth curve and not a staircase."""
        position = (times % 86400) / 3600 - 0.5  # hours since the centre of hour 0
        before = np.floor(position).astype(int)
        weight = position - before
        base = 24 * weekend
        return (1 - weight) * profile[:, base + before % 24] + weight * profile[:, base + (before + 1) % 24]

    def _error_spread(self, residual: np.ndarray, horizon: int) -> np.ndarray:
        """Robust spread of the errors this method would have made in the past,
        at lead times spread across the horizon."""
        sigma, tail = self._spreads(residual, horizon)
        # The median deviation sees only the common case. A series that switches
        # between levels, such as power when an appliance comes on, has errors
        # far larger than that a good part of the time, and they are not
        # anomalies. So the spread is at least what makes this method's own
        # past errors as rare as they would be from a normal distribution.
        return np.nan_to_num(np.fmax(sigma, tail))

    def _spreads(self, residual: np.ndarray, horizon: int) -> tuple[np.ndarray, np.ndarray]:
        """The past errors' median spread and their tail spread, each as a
        standard deviation. For normal errors the two are about equal."""
        length = residual.shape[1]
        w = self.level_window
        if length < w + 2:
            errors = residual
        else:
            origins = np.unique(np.linspace(w, length - 1, self.samples).astype(int))
            targets = np.minimum(origins + np.arange(len(origins)) % horizon, length - 1)
            windows = sliding_window_view(residual, w, axis=1)[:, origins - w]
            errors = residual[:, targets] - np.nanmedian(windows, axis=2)
        centre = np.nanmedian(errors, axis=1, keepdims=True)
        spread = np.abs(errors - centre)
        sigma = _MAD_TO_SIGMA * np.nanmedian(spread, axis=1)
        # A series that barely moves has a zero median deviation; fall back.
        std = np.nanstd(errors, axis=1)
        sigma = np.where(sigma > 0, sigma, std)
        tail = np.nanquantile(spread, TAIL, axis=1) / _NORMAL_TAIL
        return sigma, tail

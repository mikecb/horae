"""Forecasts from the forecast server on the GPU machine, with a fallback."""

from __future__ import annotations

import logging
import time

import httpx
import numpy as np

from horae.forecast.base import Forecast, Forecaster

log = logging.getLogger(__name__)


def fill_gaps(y: np.ndarray) -> np.ndarray:
    """Replace NaN with the previous value, or the next one at the start."""
    y = y.copy()
    cols = np.arange(y.shape[1])
    finite = np.isfinite(y)
    last = np.where(finite, cols, -1)
    np.maximum.accumulate(last, axis=1, out=last)
    nxt = np.where(finite, cols, y.shape[1])
    nxt = np.minimum.accumulate(nxt[:, ::-1], axis=1)[:, ::-1]
    source = np.where(last >= 0, last, np.clip(nxt, 0, y.shape[1] - 1))
    return np.nan_to_num(np.take_along_axis(y, source, axis=1))


class RemoteForecaster:
    name = "timesfm"

    def __init__(self, url: str, token: str = "", context: int = 2048, timeout: float = 120.0):
        self.url = url.rstrip("/")
        self.context = context
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(timeout=timeout, headers=headers)

    def forecast(self, histories: np.ndarray, times: np.ndarray, horizon: int, bucket: int) -> Forecast:
        if not len(histories):
            empty = np.empty((0, horizon))
            return Forecast(empty, empty, empty, self.name)
        recent = fill_gaps(histories[:, -self.context :])
        response = self._client.post(
            f"{self.url}/v1/forecast",
            json={"histories": recent.tolist(), "horizon": horizon, "bucket_seconds": bucket},
        )
        response.raise_for_status()
        body = response.json()
        median, q10, q90 = (np.asarray(body[k], dtype=float) for k in ("median", "q10", "q90"))
        if median.shape != (len(histories), horizon):
            raise ValueError(f"forecast server returned shape {median.shape}")
        return Forecast(median, q10, q90, body.get("model", self.name))

    def health(self) -> dict:
        response = self._client.get(f"{self.url}/v1/health", timeout=5.0)
        response.raise_for_status()
        return response.json()


class FallbackForecaster:
    """Use ``primary``; when it fails, use ``fallback`` and leave the primary
    alone for a while so an unreachable server does not slow every forecast."""

    def __init__(self, primary: Forecaster, fallback: Forecaster, retry_after: float = 300.0):
        self.primary = primary
        self.fallback = fallback
        self.retry_after = retry_after
        self.name = primary.name
        self.last_error: str | None = None
        self._skip_until = 0.0

    def forecast(self, histories: np.ndarray, times: np.ndarray, horizon: int, bucket: int) -> Forecast:
        if time.monotonic() >= self._skip_until:
            try:
                result = self.primary.forecast(histories, times, horizon, bucket)
                self.last_error = None
                return result
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self._skip_until = time.monotonic() + self.retry_after
                log.warning("forecast server failed, using %s: %s", self.fallback.name, self.last_error)
        return self.fallback.forecast(histories, times, horizon, bucket)

"""Forecasts from the forecast server on the GPU machine, with a fallback."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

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
    """Forecasts from the forecast server.

    Series are sent ``batch`` at a time, so the time a request takes is bounded
    however many series a site has, and a request that fails for a reason that
    may pass (a timeout, a dropped connection, a server error) is tried again
    ``retries`` times before the forecast fails.
    """

    name = "timesfm"

    def __init__(
        self,
        url: str,
        token: str = "",
        context: int = 2048,
        timeout: float = 120.0,
        batch: int = 128,
        retries: int = 1,
    ):
        self.url = url.rstrip("/")
        self.context = context
        self.batch = max(1, batch)
        self.retries = max(0, retries)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(timeout=timeout, headers=headers)

    def forecast(self, histories: np.ndarray, times: np.ndarray, horizon: int, bucket: int) -> Forecast:
        if not len(histories):
            empty = np.empty((0, horizon))
            return Forecast(empty, empty, empty, self.name)
        recent = fill_gaps(histories[:, -self.context :])
        parts = [
            self._post(recent[i : i + self.batch], horizon, bucket) for i in range(0, len(recent), self.batch)
        ]
        median, q10, q90 = (np.concatenate([p[k] for p in parts]) for k in ("median", "q10", "q90"))
        return Forecast(median, q10, q90, parts[0]["model"])

    def _post(self, recent: np.ndarray, horizon: int, bucket: int) -> dict[str, Any]:
        for attempt in range(self.retries + 1):
            try:
                response = self._client.post(
                    f"{self.url}/v1/forecast",
                    json={"histories": recent.tolist(), "horizon": horizon, "bucket_seconds": bucket},
                )
                response.raise_for_status()
                break
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                passing = isinstance(exc, httpx.TransportError) or exc.response.status_code >= 500
                if not passing or attempt == self.retries:
                    raise
                log.info("forecast request failed, trying again: %s: %s", type(exc).__name__, exc)
        body = response.json()
        out: dict[str, Any] = {k: np.asarray(body[k], dtype=float) for k in ("median", "q10", "q90")}
        if out["median"].shape != (len(recent), horizon):
            raise ValueError(f"forecast server returned shape {out['median'].shape}")
        out["model"] = body.get("model", self.name)
        return out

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
        self.last_failure: datetime | None = None
        self.in_use: str | None = None  # which forecaster made the latest forecast
        self._skip_until = 0.0
        self._retry_at: datetime | None = None

    def forecast(self, histories: np.ndarray, times: np.ndarray, horizon: int, bucket: int) -> Forecast:
        if time.monotonic() >= self._skip_until:
            try:
                result = self.primary.forecast(histories, times, horizon, bucket)
                self.last_error = None
                self._retry_at = None
                self.in_use = self.primary.name
                return result
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.last_failure = datetime.now(UTC)
                self._skip_until = time.monotonic() + self.retry_after
                self._retry_at = self.last_failure + timedelta(seconds=self.retry_after)
                log.warning("forecast server failed, using %s: %s", self.fallback.name, self.last_error)
        self.in_use = self.fallback.name
        return self.fallback.forecast(histories, times, horizon, bucket)

    def status(self) -> dict[str, Any]:
        """Whether detection is using the primary, and its latest failure.

        ``in_use`` is False once a forecast has had to fall back, even while the
        server answers a health check: a server can be reachable and still too
        slow for a forecast of every series.
        """
        return {
            "in_use": None if self.in_use is None else self.in_use == self.primary.name,
            "last_error": self.last_error,
            "last_failure": self.last_failure,
            "retry_at": self._retry_at,
        }

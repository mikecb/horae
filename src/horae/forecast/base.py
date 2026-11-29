"""The forecaster interface."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np

# Width of the 10th-to-90th percentile span of a normal distribution, in
# standard deviations. Used to turn a decile span into a scale.
DECILE_SPAN = 2.5631


@dataclass
class Forecast:
    median: np.ndarray  # [S, H]
    q10: np.ndarray  # [S, H]
    q90: np.ndarray  # [S, H]
    model: str

    @property
    def scale(self) -> np.ndarray:
        """Forecast spread expressed as a standard deviation."""
        return (self.q90 - self.q10) / DECILE_SPAN


class Forecaster(Protocol):
    name: str

    def forecast(
        self, histories: np.ndarray, times: np.ndarray, horizon: int, bucket: int
    ) -> Forecast:
        """Forecast ``horizon`` buckets past the end of each history.

        ``histories`` is [S, L] and may hold NaN. ``times`` is [L + horizon]:
        local-zone epoch seconds of each history bucket, then each future bucket.
        """
        ...

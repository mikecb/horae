"""World models: what would happen under a candidate sequence of actions.

A world model predicts. It has no idea what is wanted, so it never chooses:
that is the planner's job, against the site's objectives. Every model sits
behind the one interface here, so a learned model can be tried against the
fitted baseline and used only if it predicts better.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np


@dataclass
class Data:
    """A site's history on a model's step grid. Row k covers step ``k0 + k``.

    Targets and drivers are averages over the step and NaN where unknown.
    Levers are the share of the step each was in its "on" state."""

    step: int  # seconds
    k0: int  # step number (epoch seconds // step) of row 0
    targets: np.ndarray  # [N, T]
    drivers: np.ndarray  # [N, D]
    levers: np.ndarray  # [N, L]

    @property
    def n(self) -> int:
        return len(self.targets)

    def rows(self, lo: int, hi: int) -> Data:
        return Data(self.step, self.k0 + lo, self.targets[lo:hi], self.drivers[lo:hi], self.levers[lo:hi])


class WorldModel(Protocol):
    name: str
    context: int  # steps of history a prediction starts from

    def fit(self, data: Data) -> dict[str, Any]:
        """Learn from history. Returns a report of what was learned."""
        ...

    def predict(
        self, recent: Data, drivers: np.ndarray, schedules: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Predict the targets over the next H steps under each schedule.

        ``recent`` ends at the present. ``drivers`` is [H, D], the drivers
        expected over those steps. ``schedules`` is [P, H, L], each lever's
        share of each step spent on. Returns the mean [P, H, T] and its
        standard deviation [H, T]."""
        ...

    def dump(self) -> dict[str, Any]:
        """Everything needed to rebuild the fitted model with ``load``."""
        ...


class NotFitted(ValueError):
    """There is not enough history to fit or predict from."""


class Mixed:
    """Each target predicted by whichever model predicted it better on held-out
    history. If the learned model cannot be reached, the baseline stands in."""

    def __init__(self, baseline: WorldModel, learned: WorldModel, use_learned: list[bool]):
        self.baseline, self.learned = baseline, learned
        self.use = np.asarray(use_learned, dtype=bool)
        self.name = f"{baseline.name}+{learned.name}"
        self.context = max(baseline.context, learned.context)
        self.fell_back = False

    def predict(
        self, recent: Data, drivers: np.ndarray, schedules: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        mean, sd = self.baseline.predict(recent, drivers, schedules)
        try:
            other_mean, other_sd = self.learned.predict(recent, drivers, schedules)
        except Exception:
            self.fell_back = True
            return mean, sd
        mean, sd = mean.copy(), sd.copy()
        mean[:, :, self.use], sd[:, self.use] = other_mean[:, :, self.use], other_sd[:, self.use]
        return mean, sd


def clean(data: Data) -> np.ndarray:
    """Rows in which everything is known."""
    return (
        np.isfinite(data.targets).all(axis=1)
        & np.isfinite(data.drivers).all(axis=1)
        & np.isfinite(data.levers).all(axis=1)
    )

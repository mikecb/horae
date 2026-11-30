"""The baseline world model: each target responds linearly, one step at a time.

    y[k] = A y[k-1] + B x[k] + G u[k] + c + noise

where y are the targets, x the drivers and u the levers. For a room this is
the usual thermal model: it relaxes towards the outdoor temperature at a rate
set by its time constant, and heating adds a fixed rise per step. For a power
reading it reduces to a base load plus each device's draw. It is fitted by
least squares, needs no GPU, and every number in it can be read.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from horae.world import Data, NotFitted, clean

MIN_ROWS = 96  # a day of quarter-hours
RIDGE = 1e-6


class LinearWorld:
    name = "linear"
    context = 1

    def __init__(self) -> None:
        self.A = self.B = self.G = self.c = self.q = None
        # Its stated spread is widened by this where history showed it too sure.
        self.widen: np.ndarray | None = None

    def fit(self, data: Data) -> dict[str, Any]:
        ok = clean(data)
        use = ok[1:] & ok[:-1]  # a step and the one before it
        if use.sum() < MIN_ROWS:
            raise NotFitted(f"only {int(use.sum())} usable steps of history; {MIN_ROWS} are needed")
        y, prev = data.targets[1:][use], data.targets[:-1][use]
        x, u = data.drivers[1:][use], data.levers[1:][use]
        features = np.hstack([prev, x, u, np.ones((len(y), 1))])
        # Features are scaled so that the small ridge term treats them alike.
        scale = np.maximum(features.std(axis=0), 1e-9)
        scale[-1] = 1.0
        f = features / scale
        gram = f.T @ f + RIDGE * len(f) * np.eye(f.shape[1])
        w = np.linalg.solve(gram, f.T @ y) / scale[:, None]  # [F, T]
        t, d = y.shape[1], x.shape[1]
        self.A, self.B, self.G, self.c = w[:t].T, w[t : t + d].T, w[t + d : -1].T, w[-1]
        residual = y - features @ w
        self.q = np.cov(residual.T).reshape(t, t) if len(y) > t + 1 else np.eye(t) * residual.var()
        moved = y - prev
        explained = 1 - residual.var(axis=0) / np.maximum(moved.var(axis=0), 1e-12)
        return {
            "steps_used": int(use.sum()),
            "noise_sd": np.sqrt(np.diag(self.q)).tolist(),
            "step_explained": explained.tolist(),  # share of the step-to-step change explained
            "persistence": np.diag(self.A).tolist(),
            "driver_effect": self.B.tolist(),
            "lever_effect": self.G.tolist(),
        }

    def predict(
        self, recent: Data, drivers: np.ndarray, schedules: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        if self.A is None:
            raise NotFitted("the model has not been fitted")
        known = np.isfinite(recent.targets).all(axis=1)
        if not known.any():
            raise NotFitted("the targets have no recent reading to start from")
        y = recent.targets[np.flatnonzero(known)[-1]]
        p, h, _ = schedules.shape
        t = len(y)
        mean = np.empty((p, h, t))
        sd = np.empty((h, t))
        state = np.tile(y, (p, 1))
        cov = np.zeros((t, t))
        for k in range(h):
            state = state @ self.A.T + drivers[k] @ self.B.T + schedules[:, k] @ self.G.T + self.c
            cov = self.A @ cov @ self.A.T + self.q
            mean[:, k] = state
            sd[k] = np.sqrt(np.diag(cov))
        return mean, sd if self.widen is None else sd * self.widen

    def dump(self) -> dict[str, Any]:
        names = ("A", "B", "G", "c", "q", "widen")
        return {k: getattr(self, k).tolist() for k in names if getattr(self, k) is not None}

    @classmethod
    def load(cls, params: dict[str, Any]) -> LinearWorld:
        model = cls()
        for k, v in params.items():
            setattr(model, k, np.asarray(v, dtype=float))
        return model

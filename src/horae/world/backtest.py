"""Hold a world model to history it has not seen.

The model is fitted on the earlier part of the history and asked to predict
the rest, many steps ahead, given what the drivers and levers really did.
Its error is set beside that of assuming nothing changes, and its stated
uncertainty is checked against how often the truth fell inside it.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from horae.world import Data, WorldModel, clean

Z90 = 1.6449  # a 90% interval is this many standard deviations either side


def backtest(model: WorldModel, data: Data, horizon: int, holdout: float = 0.25) -> dict[str, Any]:
    """Fit on the first part of ``data`` and score predictions on the rest."""
    split = int(data.n * (1 - holdout))
    report = model.fit(data.rows(0, split))
    return {"fit": report, **score(model, data, split, horizon)}


def score(model: WorldModel, data: Data, start: int, horizon: int) -> dict[str, Any]:
    """Predict ``horizon`` steps from many starting points at or after row
    ``start``, and compare with what happened."""
    ok = clean(data)
    stride = max(1, horizon // 4)
    errors, naive, inside, stated = [], [], [], []
    for origin in range(max(start, model.context), data.n - horizon, stride):
        window = slice(origin - model.context, origin + horizon)
        if not ok[window].all():
            continue
        recent = data.rows(origin - model.context, origin)
        future = data.rows(origin, origin + horizon)
        mean, sd = model.predict(recent, future.drivers, future.levers[None])
        errors.append(mean[0] - future.targets)
        naive.append(recent.targets[-1] - future.targets)
        inside.append(np.abs(mean[0] - future.targets) <= Z90 * sd)
        stated.append(sd)
    if not errors:
        return {"origins": 0}
    err, base, hit = np.array(errors), np.array(naive), np.array(inside)  # [O, H, T]
    rmse = np.sqrt((err**2).mean(axis=0))
    at = sorted({0, horizon // 4, horizon // 2, horizon - 1})
    return {
        "origins": len(errors),
        "horizon": horizon,
        "rmse": np.sqrt((err**2).mean(axis=(0, 1))).tolist(),  # per target, over the horizon
        "rmse_unchanged": np.sqrt((base**2).mean(axis=(0, 1))).tolist(),
        "rmse_at": {str(k + 1): rmse[k].tolist() for k in at},
        "coverage_90": hit.mean(axis=(0, 1)).tolist(),  # should be near 0.9
        # How many times larger its errors were than it said they would be. Above
        # one, it is surer of itself than it has a right to be.
        "overconfidence": np.sqrt(
            ((err / np.maximum(np.array(stated), 1e-9)) ** 2).mean(axis=(0, 1))
        ).tolist(),
    }


def better(challenger: dict[str, Any], baseline: dict[str, Any], margin: float = 0.05) -> list[bool]:
    """The targets on which a challenger earned its place: those it predicted
    clearly better than the baseline on history neither was fitted on."""
    if not challenger.get("origins") or not baseline.get("origins"):
        return [False] * len(baseline.get("rmse", []))
    c, b = np.asarray(challenger["rmse"]), np.asarray(baseline["rmse"])
    return (c < b * (1 - margin)).tolist()

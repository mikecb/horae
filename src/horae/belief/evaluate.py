"""Bayesian comparison of the rival hypotheses for one effect.

Every rival is a model of the same thing: the effect, observed in a run of
time windows. That shared data is what makes their evidence comparable.

- *coincidence*: the effect behaves the same throughout.
- a *cause*: the effect behaves differently in windows where the cause's
  condition held than in windows where it did not.
- *unlisted*: the effect varies from one stretch of time to the next, for a
  reason nobody has proposed.

Windows can be compared within strata (blocks of the day), which stops a cause
that merely follows the clock from taking credit for a daily pattern.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import erfc, log, pi, sqrt
from typing import Any

import numpy as np

from horae.belief.likelihood import FAMILIES

DIRECTION_SAMPLES = 4000
# A cause needs its condition to have held, and not held, in this many windows
# before it can be called supported.
MIN_SUPPORT = 3
MIN_WINDOWS = 24


@dataclass
class Rival:
    id: int
    kind: str  # cause | null | catch_all
    prior: float = 1.0
    condition: np.ndarray | None = None  # [N] bool, for causes
    direction: str | None = None  # increases | decreases


@dataclass
class Result:
    log_evidence: float
    posterior: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)


def _log_normal_cdf(z: float) -> float:
    """log of the standard normal CDF, accurate far into the lower tail."""
    if z > -30:
        return log(max(0.5 * erfc(-z / sqrt(2)), 1e-300))
    return -0.5 * z * z - log(-z) - 0.5 * log(2 * pi)


def autocorrelation_discount(y: np.ndarray, phase: np.ndarray | None = None) -> float:
    """Windows next to each other are not independent, so each carries less
    evidence than a fresh observation would. Returns the factor to scale log
    evidence by: (1 - r) / (1 + r) for lag-one autocorrelation r.

    r is measured after removing the daily rhythm (``phase`` labels each
    window's place in the day) and slow movement, so that neither a regular
    cycle nor a genuine shift counts against the evidence."""
    if len(y) < 12:
        return 1.0
    if phase is not None:
        y = y.copy()
        for p in np.unique(phase):
            y[phase == p] -= np.median(y[phase == p])
    half = 12
    padded = np.pad(y, half, mode="edge")
    local = np.median(np.lib.stride_tricks.sliding_window_view(padded, 2 * half + 1), axis=1)
    r = y - local
    r = r - r.mean()
    denom = float((r * r).sum())
    if denom <= 0:
        return 1.0
    rho = float((r[1:] * r[:-1]).sum()) / denom
    rho = min(max(rho, 0.0), 0.95)
    return (1 - rho) / (1 + rho)


def compare(
    y: np.ndarray,
    kind: str,
    rivals: list[Rival],
    strata: np.ndarray,
    cells: np.ndarray,
    phase: np.ndarray | None = None,
    seed: int = 0,
) -> tuple[dict[int, Result], dict[str, Any]]:
    """Score every rival on the effect ``y`` ([N] windows, all valid).

    ``kind`` is bool, count or value. ``strata`` labels each window's block of
    the day; ``cells`` labels the stretch of time the unlisted-cause model lets
    vary. Returns a result per rival id, and facts about the comparison.
    """
    family = FAMILIES[kind](y)
    rng = np.random.default_rng(seed)
    discount = autocorrelation_discount(y.astype(float), phase)
    groups = [np.flatnonzero(strata == s) for s in np.unique(strata)]

    results: dict[int, Result] = {}
    for rival in rivals:
        if rival.kind == "null":
            results[rival.id] = Result(sum(family.logml(y[g]) for g in groups))
        elif rival.kind == "catch_all":
            total = 0.0
            for c in np.unique(cells):
                total += family.logml(y[cells == c])
            results[rival.id] = Result(total, detail={"stretches": int(len(np.unique(cells)))})
        else:
            results[rival.id] = _cause(y, family, rival, groups, rng)

    weights = np.array([max(r.prior, 0.0) for r in rivals], dtype=float)
    logs = np.array([results[r.id].log_evidence for r in rivals]) * discount
    with np.errstate(divide="ignore"):
        score = np.log(weights) + logs
    score -= score.max()
    posterior = np.exp(score)
    posterior /= posterior.sum()
    for rival, p in zip(rivals, posterior):
        results[rival.id].posterior = float(p)
    return results, {"windows": int(len(y)), "family": family.name, "discount": round(discount, 4)}


def _cause(y, family, rival: Rival, groups: list[np.ndarray], rng) -> Result:
    held = rival.condition
    total = 0.0
    agree: list[float] = []
    contrasts = 0  # strata in which the condition both held and did not
    gap_sum = weight_sum = 0.0
    for g in groups:
        on, off = y[g][held[g]], y[g][~held[g]]
        if len(on) and len(off):
            contrasts += 1
            weight = len(on) * len(off) / (len(on) + len(off))
            gap_sum += weight * (family.level(on) - family.level(off))
            weight_sum += weight
        total += family.logml(on) + family.logml(off)
        if rival.direction and len(on) and len(off):
            a = family.sample(on, rng, DIRECTION_SAMPLES)
            b = family.sample(off, rng, DIRECTION_SAMPLES)
            gap = a - b if rival.direction == "increases" else b - a
            # Probability the effect moves the claimed way, from a normal
            # approximation so that it stays meaningful when it is tiny.
            log_p = _log_normal_cdf(float(gap.mean()) / max(float(gap.std()), 1e-12))
            # Claiming a direction halves what the model allows, so being right
            # earns up to a factor of two and being wrong costs all the
            # evidence that the two regimes differ.
            total += log(2) + log_p
            agree.append(float(np.exp(log_p)))
    on, off = y[held], y[~held]
    detail: dict[str, Any] = {
        "windows_condition_held": int(len(on)),
        "windows_condition_not_held": int(len(off)),
        "effect_when_held": family.level(on),
        "effect_when_not_held": family.level(off),
        "unit": family.unit,
    }
    if weight_sum:
        # The difference the condition makes, comparing like with like: an
        # average of the differences seen within each part of the day.
        detail["difference"] = gap_sum / weight_sum
    if family.name != "normal":
        detail["effect_events_when_held"] = float(on.sum())
    if agree:
        detail["direction_probability"] = round(float(np.mean(agree)), 3)
    if not len(on) or not len(off):
        # With the condition never (or always) holding, the data cannot tell
        # this rival from coincidence, and it keeps only its prior share.
        detail["untestable"] = "condition never held" if not len(on) else "condition always held"
    elif not contrasts:
        # The condition follows the clock exactly, so its effect cannot be
        # told apart from the time of day.
        detail["untestable"] = "condition only varies with the time of day"
    return Result(total, detail=detail)


def enough_support(result: Result, windows: int) -> bool:
    """Whether a cause has been seen often enough to be called supported."""
    d = result.detail
    if windows < MIN_WINDOWS or "untestable" in d:
        return False
    if min(d.get("windows_condition_held", 0), d.get("windows_condition_not_held", 0)) < MIN_SUPPORT:
        return False
    return d.get("effect_events_when_held", MIN_SUPPORT) >= MIN_SUPPORT

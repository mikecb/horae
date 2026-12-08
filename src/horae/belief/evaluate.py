"""Bayesian comparison of the rival hypotheses for one effect.

Every rival is a model of the same thing: the effect, observed in a run of
time windows. That shared data is what makes their evidence comparable.

- *coincidence*: the effect behaves the same throughout.
- a *cause*: the effect behaves differently in windows where the cause's
  condition held than in windows where it did not. Causes are not exclusive:
  two can both be real.
- *unlisted*: the effect varies from one stretch of time to the next, for a
  reason nobody has proposed.

Windows can be compared within strata (blocks of the day), which stops a cause
that merely follows the clock from taking credit for a daily pattern.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import erfc, exp, log, pi, sqrt
from typing import Any

import numpy as np

from horae.belief.likelihood import FAMILIES

DIRECTION_SAMPLES = 4000
# A cause needs its condition to have held, and not held, in this many windows
# before it can be called supported.
MIN_SUPPORT = 3
MIN_WINDOWS = 24
# A condition that changes slowly, such as a season, cannot be told apart from
# any slow drift in the effect: one spring looks like one trend. So it is not
# called supported or refuted until it has switched on or off this many times.
# Measured on drifting null data (tests/test_calendar.py): at 16 switches, a
# condition with no effect is called supported in under 5% of runs; at 1 switch
# (a single season), in about half of them.
MIN_SWITCHES = 16


@dataclass
class Rival:
    id: int
    kind: str  # cause | null | catch_all
    prior: float = 1.0
    condition: np.ndarray | None = None  # [N] bool, for causes
    direction: str | None = None  # increases | decreases
    min_switches: int = 0  # how often the condition must change before it can be judged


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


MAX_JOINT = 12  # causes considered in combination; the rest are judged singly


def compare(
    y: np.ndarray,
    kind: str,
    rivals: list[Rival],
    strata: np.ndarray,
    cells: np.ndarray,
    phase: np.ndarray | None = None,
    seed: int = 0,
    clock: str = "time of day",
) -> tuple[dict[int, Result], dict[str, Any]]:
    """Score every rival on the effect ``y`` ([N] windows, all valid).

    ``kind`` is bool, count or value. ``strata`` labels each window's block of
    the day (or, for windows of whole days, its month of the year: ``clock``
    names which); ``cells`` labels the stretch of time the unlisted-cause model lets
    vary. Returns a result per rival id, and facts about the comparison.

    More than one cause can be real at once, so the models compared are
    coincidence, the unlisted cause, each cause alone and each pair of causes
    together. A cause's posterior is the total probability of the models that
    include it. Coincidence and the unlisted cause exclude everything else.
    """
    family = FAMILIES[kind](y)
    rng = np.random.default_rng(seed)
    discount = autocorrelation_discount(y.astype(float), phase)
    _, stratum = np.unique(strata, return_inverse=True)
    causes = [r for r in rivals if r.kind == "cause"]

    results: dict[int, Result] = {}
    # Each model: (ids of the causes in it, log evidence, prior weight).
    models: list[tuple[tuple[int, ...], float, float]] = []
    other: list[tuple[int, float, float]] = []  # coincidence and the unlisted cause
    for rival in rivals:
        weight = max(rival.prior, 0.0)
        if rival.kind == "null":
            evidence, _ = _joint(y, family, [], stratum, rng, clock)
            results[rival.id] = Result(evidence)
            models.append(((), evidence, weight))
        elif rival.kind == "catch_all":
            evidence = sum(family.logml(y[cells == c]) for c in np.unique(cells))
            results[rival.id] = Result(evidence, detail={"stretches": int(len(np.unique(cells)))})
            other.append((rival.id, evidence, weight))
        else:
            evidence, detail = _joint(y, family, [rival], stratum, rng, clock)
            results[rival.id] = Result(evidence, detail=detail)
            models.append(((rival.id,), evidence, weight))
    if not any(ids == () for ids, _, _ in models):
        models.append(((), _joint(y, family, [], stratum, rng)[0], 1.0))

    strongest = sorted(causes, key=lambda r: -results[r.id].log_evidence)[:MAX_JOINT]
    for i, first in enumerate(strongest):
        for second in strongest[i + 1 :]:
            evidence, _ = _joint(y, family, [first, second], stratum, rng)
            models.append(((first.id, second.id), evidence, max(first.prior, 0) * max(second.prior, 0)))

    logs = np.array([e for _, e, _ in models] + [e for _, e, _ in other]) * discount
    weights = np.array([w for _, _, w in models] + [w for _, _, w in other], dtype=float)
    with np.errstate(divide="ignore"):
        score = np.log(weights) + logs
    score -= score.max()
    posterior = np.exp(score)
    posterior /= posterior.sum()

    for rival in rivals:
        results[rival.id].posterior = 0.0
    ranked = []
    for (ids, _, _), p in zip(models, posterior):
        ranked.append({"causes": list(ids), "posterior": round(float(p), 4)})
        if not ids:
            null = next((r for r in rivals if r.kind == "null"), None)
            if null:
                results[null.id].posterior = float(p)
        for i in ids:
            results[i].posterior += float(p)
    for (rid, _, _), p in zip(other, posterior[len(models) :]):
        results[rid].posterior = float(p)
    null_evidence, null_weight = next((e, w) for ids, e, w in models if ids == ())
    for r in causes:
        results[r.id].posterior = min(results[r.id].posterior, 1.0)
        # How the cause fares against coincidence with no other cause in the
        # picture. A cause can be strong here and still have a low posterior,
        # when another hypothesis describes the same thing more sharply.
        gap = discount * (results[r.id].log_evidence - null_evidence)
        with np.errstate(divide="ignore"):
            gap += float(np.log(max(r.prior, 0.0))) - float(np.log(null_weight))
        alone = 1 / (1 + exp(-min(max(gap, -700), 700)))
        results[r.id].detail["alone_vs_coincidence"] = round(alone, 4)
        if results[r.id].posterior <= 0.01 and alone >= 0.9:
            # It explains the effect, but another hypothesis explains the same
            # thing better. That makes it redundant, not false.
            results[r.id].detail["overshadowed"] = True
    ranked.sort(key=lambda m: -m["posterior"])
    return results, {
        "windows": int(len(y)),
        "family": family.name,
        "discount": round(discount, 4),
        "models": [m for m in ranked[:5] if m["posterior"] >= 0.001],
    }


def _joint(
    y, family, members: list[Rival], stratum: np.ndarray, rng, clock: str = "time of day"
) -> tuple[float, dict[str, Any]]:
    """Evidence for the model in which the effect depends on exactly these
    causes' conditions (none of them: coincidence), within each part of the day.

    The windows are split by part of the day and by which conditions held, and
    each split gets its own level. Returns the log evidence and, for a single
    cause, the facts reported about it."""
    label = stratum.astype(np.int64)
    for r in members:
        label = label * 2 + r.condition
    total = sum(family.logml(y[label == v]) for v in np.unique(label))

    detail: dict[str, Any] = {}
    for k, rival in enumerate(members):
        held = rival.condition
        # Compare like with like: same part of the day, same state of the
        # other cause in the model.
        rest = stratum.astype(np.int64)
        for j, r in enumerate(members):
            if j != k:
                rest = rest * 2 + r.condition
        direction_p: float | None = None
        contrasts = 0
        gap_sum = weight_sum = 0.0
        pooled = np.zeros(DIRECTION_SAMPLES)
        for g in np.unique(rest):
            on, off = y[(rest == g) & held], y[(rest == g) & ~held]
            if not (len(on) and len(off)):
                continue
            contrasts += 1
            weight = len(on) * len(off) / (len(on) + len(off))
            gap_sum += weight * (family.level(on) - family.level(off))
            weight_sum += weight
            if rival.direction:
                a = family.sample(on, rng, DIRECTION_SAMPLES)
                b = family.sample(off, rng, DIRECTION_SAMPLES)
                pooled += weight * (a - b)
        if rival.direction and weight_sum:
            # A direction is one claim about the cause, not one per part of the
            # day: if it raises the effect, it does so morning and evening
            # alike. So it is judged once, on the like-for-like difference
            # averaged over the parts of the day, as ``difference`` is below.
            gap = pooled / weight_sum
            if rival.direction == "decreases":
                gap = -gap
            # Probability the effect moves the claimed way, from a normal
            # approximation so that it stays meaningful when it is tiny.
            log_p = _log_normal_cdf(float(gap.mean()) / max(float(gap.std()), 1e-12))
            # Claiming a direction halves what the model allows, so being right
            # earns up to a factor of two and being wrong costs all the
            # evidence that the two regimes differ.
            total += log(2) + log_p
            direction_p = float(np.exp(log_p))
        if len(members) > 1:
            continue
        on, off = y[held], y[~held]
        detail = {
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
        if direction_p is not None:
            detail["direction_probability"] = round(direction_p, 3)
        if not len(on) or not len(off):
            # With the condition never (or always) holding, the data cannot
            # speak to this cause, and it keeps its prior.
            detail["untestable"] = "condition never held" if not len(on) else "condition always held"
        elif not contrasts:
            # The condition follows the clock exactly, so its effect cannot be
            # told apart from the time of day (or of year).
            detail["untestable"] = f"condition only varies with the {clock}"
        else:
            switches = int(np.count_nonzero(held[1:] != held[:-1]))
            if switches < rival.min_switches:
                detail["switches"] = switches
                detail["too_slow"] = (
                    f"the condition changed {switches} times in the range; it must change "
                    f"{rival.min_switches} times before it can be told apart from a slow trend"
                )
    return float(total), detail


def enough_support(result: Result, windows: int) -> bool:
    """Whether a cause has been seen often enough to be called supported."""
    d = result.detail
    if windows < MIN_WINDOWS or "untestable" in d or "too_slow" in d:
        return False
    if min(d.get("windows_condition_held", 0), d.get("windows_condition_not_held", 0)) < MIN_SUPPORT:
        return False
    return d.get("effect_events_when_held", MIN_SUPPORT) >= MIN_SUPPORT

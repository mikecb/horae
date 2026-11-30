"""Choosing a schedule: search what the levers could do, and rank by objectives.

The planner asks a world model what each candidate schedule would lead to and
ranks the answers the way objectives are always ranked, never summed: first no
limit crossed, then each service-level objective kept within what it is
allowed to miss, then the least budget used. Among schedules level on all of
those, the one that misses its objectives least and switches least wins.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from horae.objectives import rank_key
from horae.world import Data, WorldModel

EXHAUSTIVE = 12  # choices (blocks times levers) up to which every schedule is tried
POPULATION, ELITE, ROUNDS, SMOOTH = 300, 30, 20, 0.7
NEGLIGIBLE = 0.01  # a chance of crossing a limit below this, in one step, is not counted
LIMIT_GRAIN = 0.05  # expected steps across a limit that count as a difference
SLO_GRAIN = 0.25  # expected steps out of band that count as a difference
BUDGET_GRAIN = 0.002  # share of a budget's cap that counts as a difference


@dataclass
class Goal:
    """An objective as the planner reads it over one horizon."""

    objective: dict[str, Any]
    target: int  # which of the model's targets it is on
    allowed: float = 0.0  # service-level objective: steps of the horizon it may miss
    per_step: float = 1.0  # budget: units used per step per unit of the series


def goals_for(objectives: list[dict[str, Any]], targets: list[str], step: int, horizon: int) -> list[Goal]:
    """The objectives on the model's targets, highest-ranked first."""
    found = []
    for obj in sorted(objectives, key=lambda o: rank_key(o, o.get("status"))):
        if not obj.get("enabled", True) or obj.get("series") not in targets:
            continue
        banded = obj.get("min") is not None or obj.get("max") is not None
        if obj["kind"] in ("limit", "slo") and not banded:
            continue
        goal = Goal(obj, targets.index(obj["series"]))
        if obj["kind"] == "slo":
            # It may miss its share of the horizon, less if little of its
            # allowance for the window is left.
            left = (obj.get("status") or {}).get("remaining_share")
            share = 1.0 if left is None else float(np.clip(left, 0.0, 1.0))
            goal.allowed = (1 - obj["target"]) * horizon * share
        elif obj["kind"] == "budget":
            goal.per_step = (step / 3600 if obj.get("rate") else 1.0) * obj.get("scale", 1.0)
        found.append(goal)
    return found


def _cdf(z: np.ndarray) -> np.ndarray:
    """The standard normal distribution function (Abramowitz and Stegun 7.1.26)."""
    x = np.abs(z) / np.sqrt(2.0)
    t = 1.0 / (1.0 + 0.3275911 * x)
    poly = t * (0.254829592 + t * (-0.284496736 + t * (1.421413741 + t * (-1.453152027 + t * 1.061405429))))
    erf = 1.0 - poly * np.exp(-x * x)
    return 0.5 * (1.0 + np.sign(z) * erf)


def outside(mean: np.ndarray, sd: np.ndarray, obj: dict[str, Any]) -> np.ndarray:
    """The chance each predicted value is outside the objective's bounds."""
    sd = np.maximum(sd, 1e-9)
    p = np.zeros_like(mean)
    if obj.get("min") is not None:
        p += _cdf((obj["min"] - mean) / sd)
    if obj.get("max") is not None:
        p += 1.0 - _cdf((obj["max"] - mean) / sd)
    return p


def measure(mean: np.ndarray, sd: np.ndarray, goals: list[Goal]) -> np.ndarray:
    """What each schedule does to each goal: expected steps outside its bounds
    for a limit or a service-level objective, units used for a budget. [P, G]"""
    out = np.zeros((mean.shape[0], len(goals)))
    for g, goal in enumerate(goals):
        obj, m = goal.objective, mean[:, :, goal.target]
        if obj["kind"] == "budget":
            out[:, g] = m.sum(axis=1) * goal.per_step
            continue
        p = outside(m, sd[:, goal.target], obj)
        if obj["kind"] == "limit":
            p = np.where(p < NEGLIGIBLE, 0.0, p)
        out[:, g] = p.sum(axis=1)
    return out


def keys(measured: np.ndarray, switches: np.ndarray, goals: list[Goal]) -> np.ndarray:
    """Sort keys, most important first; lower is better in every column."""
    first, second = [], []
    for g, goal in enumerate(goals):
        obj, col = goal.objective, measured[:, g]
        if obj["kind"] == "limit":
            first.append(np.round(col / LIMIT_GRAIN))
        elif obj["kind"] == "slo":
            first.append(np.round(np.maximum(col - goal.allowed, 0.0) / SLO_GRAIN))
            second.append(np.round(col / SLO_GRAIN))  # once within allowance, fewer misses still wins a tie
        else:
            first.append(np.round(col / (abs(obj["cap"]) * BUDGET_GRAIN)))
    return np.column_stack([*first, *second, switches])


def best_of(k: np.ndarray) -> np.ndarray:
    """Row numbers in order, best first."""
    return np.lexsort(k.T[::-1])


@dataclass
class Plan:
    schedule: np.ndarray  # [H, L] of 0 and 1
    mean: np.ndarray  # [H, T]
    sd: np.ndarray  # [H, T]
    measured: np.ndarray  # [G]
    left_alone: np.ndarray  # [G], the same if the levers stay as they are
    left_mean: np.ndarray  # [H, T]
    goals: list[Goal]
    tried: int
    changes: bool  # whether it differs from leaving the levers as they are


def guarded(
    model: WorldModel, recent: Data, drivers: np.ndarray, goals: list[Goal], current: np.ndarray, **how: Any
) -> tuple[Plan, str]:
    """Plan, without leaving a limit to a learned model alone.

    A search finds whatever a model gets wrong in its favour, and a learned
    model is at its worst on schedules unlike any in its history. So a plan
    made with one is put to the baseline as well, and if the baseline says it
    is worse for any limit than the baseline's own plan, the baseline's plan is
    used. Returns the plan and the name of the model it rests on."""
    found = plan(model, recent, drivers, goals, current, **how)
    baseline = getattr(model, "baseline", None)
    if baseline is None:
        return found, model.name
    safe = plan(baseline, recent, drivers, goals, current, **how)
    second = measure(*baseline.predict(recent, drivers, found.schedule[None].astype(float)), goals)[0]
    for g, goal in enumerate(goals):
        if goal.objective["kind"] == "limit" and second[g] > safe.measured[g] + LIMIT_GRAIN:
            return safe, baseline.name
    return found, model.name


def plan(
    model: WorldModel,
    recent: Data,
    drivers: np.ndarray,
    goals: list[Goal],
    current: np.ndarray,
    *,
    dwell: int = 1,
    seed: int = 0,
) -> Plan:
    """The best schedule for the levers over the horizon of ``drivers``.

    ``current`` is each lever's state now (0 or 1). A lever may change only
    every ``dwell`` steps."""
    horizon, levers = len(drivers), len(current)
    blocks = -(-horizon // dwell)
    current = np.asarray(current, dtype=float).round()

    def expand(cands: np.ndarray) -> np.ndarray:  # [P, blocks, L] -> [P, H, L]
        return np.repeat(cands, dwell, axis=1)[:, :horizon]

    tried = 0

    def evaluate(cands: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        nonlocal tried
        tried += len(cands)
        mean, sd = model.predict(recent, drivers, expand(cands))
        measured = measure(mean, sd, goals)
        path = np.concatenate([np.tile(current, (len(cands), 1, 1)), cands], axis=1)
        switches = np.abs(np.diff(path, axis=1)).sum(axis=(1, 2))
        return keys(measured, switches, goals), measured, mean, sd

    hold = np.tile(current, (blocks, 1))
    seeds = np.stack([hold, np.zeros_like(hold), np.ones_like(hold)])
    size = blocks * levers
    if size <= EXHAUSTIVE:
        bits = (np.arange(2**size)[:, None] >> np.arange(size)) & 1
        cands = bits.reshape(-1, blocks, levers).astype(float)
        k, measured, mean, sd = evaluate(cands)
        top = best_of(k)[0]
        best = cands[top]
    else:
        rng = np.random.default_rng(seed)
        prob = np.full((blocks, levers), 0.5)
        best = hold
        for _ in range(ROUNDS):
            drawn = (rng.random((POPULATION, blocks, levers)) < prob).astype(float)
            cands = np.concatenate([seeds, best[None], drawn])
            k, *_ = evaluate(cands)
            order = best_of(k)
            best = cands[order[0]]
            prob = np.clip(SMOOTH * cands[order[:ELITE]].mean(axis=0) + (1 - SMOOTH) * prob, 0.02, 0.98)
        # Then try every single change to the best found, until none helps.
        for _ in range(4 * size):
            flips = np.tile(best, (size, 1, 1)).reshape(size, size)
            flips[np.arange(size), np.arange(size)] = 1 - flips[np.arange(size), np.arange(size)]
            cands = np.concatenate([best[None], flips.reshape(size, blocks, levers)])
            k, *_ = evaluate(cands)
            top = best_of(k)[0]
            if top == 0:
                break
            best = cands[top]

    _, measured, mean, sd = evaluate(np.stack([best, hold]))
    schedule = expand(best[None])[0].astype(int)
    changes = bool((best != hold).any())
    return Plan(schedule, mean[0], sd, measured[0], measured[1], mean[1], goals, tried, changes)

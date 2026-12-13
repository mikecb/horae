"""Objectives: what a site is trying to achieve, and how it is doing.

Three kinds, each in its own units, never converted into one another:

- a *limit* is a bound a signal must never cross;
- a *service-level objective* is a condition that must hold for a target
  share of a rolling window, which leaves an error budget for the rest;
- a *budget* is a cap on a quantity summed over a period.

They are ranked, not summed: limits, then service-level objectives, then
budgets. Nothing is assumed: with no objectives declared, nothing changes.
"""

from __future__ import annotations

import time as _time
from datetime import UTC, datetime, timedelta, tzinfo
from fnmatch import fnmatchcase
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from horae import signals
from horae.series import MAX_FILL
from horae.signals import Condition
from horae.store import MetaStore

LOOKAHEAD = 6 * 3600  # a limit is at risk if the current trend reaches it within this
KIND_ORDER = {"limit": 0, "slo": 1, "budget": 2}
# What a miss costs, most serious first. This is "most conservative first".
CLASS_ORDER = {"protect": 0, "available": 1, "comfort": 2, "efficiency": 3}
PERIODS = ("day", "week", "month")


class ObjectiveIn(BaseModel):
    name: str = Field(min_length=1)
    kind: Literal["limit", "slo", "budget"]
    series: str | None = Field(
        default=None,
        description="A series id. For a limit it may be a pattern such as reading:sensor.*_temperature.",
    )
    min: float | None = Field(default=None, description="Limit or band: the value must not be below this.")
    max: float | None = Field(default=None, description="Limit or band: the value must not be above this.")
    signal: Condition | None = Field(
        default=None, description="For a service-level objective on something other than a series band."
    )
    good_when: bool = Field(default=True, description="Whether `signal` being true is the good case.")
    target: float | None = Field(
        default=None, gt=0, lt=1, description="Share of the window that must be good."
    )
    window_seconds: int | None = Field(default=None, ge=3600, description="Rolling window of the objective.")
    when: list[Condition] = Field(
        default_factory=list,
        description="Only count times when any of these holds, such as a space being occupied.",
    )
    cap: float | None = Field(
        default=None, gt=0, description="Budget: the most that may be used in a period."
    )
    period: Literal["day", "week", "month"] | None = None
    rate: bool = Field(
        default=False, description="Budget: the series is a rate (such as watts) to be summed over time."
    )
    scale: float = Field(default=1.0, description="Budget: multiplies the sum, e.g. 0.001 for W·h to kWh.")
    unit: str | None = None
    importance: Literal["protect", "available", "comfort", "efficiency"] = Field(
        default="comfort", description="What a miss costs. Ranks service-level objectives against each other."
    )
    priority: int | None = Field(
        default=None, description="An explicit rank within its kind; lower is first."
    )
    test_share: float = Field(
        default=0.1, ge=0, le=1, description="Share of the error budget tests may spend."
    )
    enabled: bool = True

    @model_validator(mode="after")
    def _check(self) -> ObjectiveIn:
        banded = self.min is not None or self.max is not None
        if self.kind == "limit" and not (self.series and banded):
            raise ValueError("a limit needs a series and a min or max")
        if self.kind == "slo":
            if self.target is None or self.window_seconds is None:
                raise ValueError("a service-level objective needs a target and window_seconds")
            if bool(self.series and banded) == bool(self.signal):
                raise ValueError("give either a series with min or max, or a signal")
        if self.kind == "budget" and not (self.series and self.cap and self.period):
            raise ValueError("a budget needs a series, a cap and a period")
        return self


class Objective(ObjectiveIn):
    id: int
    created: datetime
    status: dict[str, Any] = Field(default_factory=dict, description="How it stands now.")


def rank_key(obj: dict[str, Any], status: dict[str, Any] | None = None) -> tuple:
    """Sort key: limits, then service-level objectives, then budgets. Within a
    kind an explicit priority wins; otherwise the more serious class, then the
    stricter target, then whichever has less of its allowance left."""
    left = (status or {}).get("remaining_share")
    return (
        KIND_ORDER[obj["kind"]],
        obj["priority"] if obj.get("priority") is not None else 1_000_000,
        CLASS_ORDER[obj.get("importance", "comfort")],
        -(obj.get("target") or 0.0),
        left if left is not None else 1.0,
        obj["id"],
    )


def _bad(values: np.ndarray, obj: dict[str, Any]) -> np.ndarray:
    """Where a series is outside the objective's bounds. NaN is neither."""
    out = np.zeros(len(values), dtype=bool)
    with np.errstate(invalid="ignore"):
        if obj.get("min") is not None:
            out |= values < obj["min"]
        if obj.get("max") is not None:
            out |= values > obj["max"]
    return out


def period_start(period: str, now: datetime, where: tzinfo | None = None) -> datetime:
    """Start of the current calendar period in the site's zone (the host's if None)."""
    local = now.astimezone(where)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        start -= timedelta(days=start.weekday())
    elif period == "month":
        start = start.replace(day=1)
    return start.astimezone(UTC)


def period_end(period: str, now: datetime, where: tzinfo | None = None) -> datetime:
    start = period_start(period, now, where).astimezone(where)
    if period == "day":
        end = start + timedelta(days=1)
    elif period == "week":
        end = start + timedelta(days=7)
    else:
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    # Re-read the zone at the far end, in case daylight saving changes between.
    if where is not None:
        return end.replace(tzinfo=where).astimezone(UTC)  # a named zone's offset follows the date
    return datetime.fromtimestamp(_time.mktime(end.replace(tzinfo=None).timetuple()), UTC)


class Objectives:
    def __init__(self, meta: MetaStore, ctx: signals.Context):
        self.meta = meta
        self.ctx = ctx
        self.statuses: dict[int, dict[str, Any]] = {}

    # Records

    def create(self, spec: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        new_id = self.meta.insert_objective(spec)
        self.refresh(now)
        return self.get(new_id)

    def get(self, objective_id: int) -> dict[str, Any] | None:
        obj = self.meta.get_objective(objective_id)
        if obj is None:
            return None
        return {**obj, "status": self.statuses.get(objective_id, {"status": "unknown"})}

    def list(self) -> list[dict[str, Any]]:
        """Every objective with its status, highest-ranked first."""
        found = [
            {**o, "status": self.statuses.get(o["id"], {"status": "unknown"})}
            for o in self.meta.list_objectives()
        ]
        return sorted(found, key=lambda o: rank_key(o, o["status"]))

    def delete(self, objective_id: int) -> bool:
        self.statuses.pop(objective_id, None)
        return self.meta.delete_objective(objective_id)

    def touching(self, series: str) -> list[dict[str, Any]]:
        """Enabled objectives defined on a series, highest-ranked first."""
        return [
            o for o in self.list() if o["enabled"] and o.get("series") and fnmatchcase(series, o["series"])
        ]

    # Status

    def refresh(self, now: datetime | None = None) -> dict[int, dict[str, Any]]:
        """Work out where every objective stands, and announce any change."""
        now = now or datetime.now(UTC)
        fresh: dict[int, dict[str, Any]] = {}
        for obj in self.meta.list_objectives():
            if not obj["enabled"]:
                continue
            try:
                fresh[obj["id"]] = getattr(self, f"_{obj['kind']}")(obj, now)
            except Exception as exc:  # one bad objective must not hide the others
                fresh[obj["id"]] = {"status": "unknown", "error": f"{type(exc).__name__}: {exc}"}
            before = self.statuses.get(obj["id"], {}).get("status")
            after = fresh[obj["id"]]["status"]
            if before != after:
                self.meta.emit(f"objective.{after}", objective_id=obj["id"], name=obj["name"])
        self.statuses = fresh
        return fresh

    def _values(self, series: str, lo: int, hi: int) -> np.ndarray:
        # Read a little further back, so that a reading from just before the
        # range is carried into it as it would be anywhere else.
        lead = MAX_FILL
        values, _ = signals.evaluate({"kind": "series", "series": series}, self.ctx, lo - lead, hi)
        return values.astype(float)[lead:]

    def _limit(self, obj: dict[str, Any], now: datetime) -> dict[str, Any]:
        bucket = self.ctx.bucket
        hi = int(now.timestamp()) // bucket + 1
        lo = hi - 86400 // bucket
        names = [obj["series"]]
        if any(c in obj["series"] for c in "*?["):
            seen = self.ctx.events.series_summary(now - timedelta(days=1), now + timedelta(seconds=bucket))
            names = [s["id"] for s in seen if fnmatchcase(s["id"], obj["series"])]
        worst: dict[str, Any] | None = None
        order = {"breached": 0, "at_risk": 1, "ok": 2}
        for name in names:
            values = self._values(name, lo, hi)
            known = np.flatnonzero(np.isfinite(values))
            if not len(known):
                continue
            value = float(values[known[-1]])
            bad = _bad(values, obj)
            # How far inside the nearer bound it is; negative once outside.
            margins = [value - obj["min"]] if obj.get("min") is not None else []
            margins += [obj["max"] - value] if obj.get("max") is not None else []
            margin = min(margins)
            status, projected = "ok", None
            if margin < 0 or bad[-12:].any():
                status = "breached"
            else:
                recent = known[known >= len(values) - 12]
                if len(recent) >= 4:
                    slope = float(np.polyfit(recent, values[recent], 1)[0])  # per bucket
                    toward = -slope if obj.get("min") is not None and value - obj["min"] == margin else slope
                    if toward > 0 and margin / toward * bucket <= LOOKAHEAD:
                        status, projected = "at_risk", int(margin / toward * bucket)
            found = {
                "status": status,
                "series": name,
                "value": value,
                "margin": margin,
                "violated_seconds_24h": int(bad.sum()) * bucket,
                "projected_breach_seconds": projected,
            }
            if worst is None or (order[status], margin) < (order[worst["status"]], worst["margin"]):
                worst = found
        return worst or {"status": "unknown"}

    def _slo(self, obj: dict[str, Any], now: datetime) -> dict[str, Any]:
        bucket = self.ctx.bucket
        hi = int(now.timestamp()) // bucket + 1
        lo = hi - obj["window_seconds"] // bucket
        if obj.get("series"):
            values = self._values(obj["series"], lo, hi)
            known = np.isfinite(values)
            bad = _bad(values, obj)
        else:
            held, _ = signals.evaluate(obj["signal"], self.ctx, lo, hi)
            known = np.ones(hi - lo, dtype=bool)
            bad = (held > 0) != bool(obj.get("good_when", True))
        counted = known.copy()
        if obj.get("when"):
            gate = np.zeros(hi - lo, dtype=bool)
            for spec in obj["when"]:
                gate |= signals.evaluate(spec, self.ctx, lo, hi)[0] > 0
            counted &= gate
        n, n_bad = int(counted.sum()), int((bad & counted).sum())
        if n == 0:
            return {"status": "unknown", "unknown_seconds": int((~known).sum()) * bucket}
        allowance = 1 - obj["target"]
        allowed = allowance * n

        def burn(buckets: int) -> float | None:
            recent = counted[-buckets:]
            return float((bad[-buckets:] & recent).sum() / recent.sum() / allowance) if recent.any() else None

        short, long = burn(3600 // bucket), burn(6 * 3600 // bucket)
        status = "ok"
        if n_bad > allowed:
            status = "breached"
        elif (short or 0) > 1 and (long or 0) > 1:
            status = "at_risk"
        return {
            "status": status,
            "compliance": (n - n_bad) / n,
            "counted_seconds": n * bucket,
            "bad_seconds": n_bad * bucket,
            # A gap in the data is unknown: it counts neither for nor against.
            "unknown_seconds": int((~known).sum()) * bucket,
            "error_budget_seconds": allowed * bucket,
            "remaining_seconds": (allowed - n_bad) * bucket,
            "remaining_share": (allowed - n_bad) / allowed if allowed else 0.0,
            "burn_rate_1h": short,
            "burn_rate_6h": long,
            "test_allowance_seconds": obj.get("test_share", 0.1) * allowance * obj["window_seconds"],
        }

    def _budget(self, obj: dict[str, Any], now: datetime) -> dict[str, Any]:
        bucket = self.ctx.bucket
        where = self.ctx.zone
        start, end = period_start(obj["period"], now, where), period_end(obj["period"], now, where)
        lo = int(start.timestamp()) // bucket
        hi = int(now.timestamp()) // bucket + 1
        values = self._values(obj["series"], lo, hi)
        if not np.isfinite(values).any():
            return {"status": "unknown", "period_start": start, "period_end": end}
        per_bucket = bucket / 3600 if obj.get("rate") else 1.0
        spent = float(np.nansum(values) * per_bucket * obj.get("scale", 1.0))
        elapsed = (now - start) / (end - start)
        projected = spent / elapsed if elapsed >= 0.05 else None
        status = "ok"
        if spent > obj["cap"]:
            status = "breached"
        elif projected is not None and projected > obj["cap"]:
            status = "at_risk"
        return {
            "status": status,
            "spent": spent,
            "cap": obj["cap"],
            "remaining": obj["cap"] - spent,
            "remaining_share": (obj["cap"] - spent) / obj["cap"],
            "projected": projected,
            "period_start": start,
            "period_end": end,
            "unknown_seconds": int((~np.isfinite(values)).sum()) * bucket,
        }

    def test_spending(self, obj: dict[str, Any], now: datetime) -> float:
        """Seconds of an objective's error budget used up inside deliberate tests,
        within its current window."""
        if obj["kind"] != "slo" or not obj.get("series"):
            return 0.0
        bucket = self.ctx.bucket
        hi = int(now.timestamp()) // bucket + 1
        lo = hi - obj["window_seconds"] // bucket
        effect = {"kind": "series", "series": obj["series"]}
        tested = np.zeros(hi - lo, dtype=bool)
        for rs in self.meta.list_rival_sets():
            if rs["effect"] != effect:
                continue
            for span in self.meta.list_interventions(rival_set_id=rs["id"]):
                a = int(datetime.fromisoformat(span["since"]).timestamp()) // bucket - lo
                b = int(datetime.fromisoformat(span["until"]).timestamp()) // bucket - lo
                tested[max(a, 0) : max(b, 0)] = True
        if not tested.any():
            return 0.0
        return float((_bad(self._values(obj["series"], lo, hi), obj) & tested).sum() * bucket)


EPS = 1e-3  # a normalized effect smaller than this is treated as none


def effects(
    touched: list[dict[str, Any]],
    y: np.ndarray,
    held: np.ndarray,
    window_seconds: int,
    weight: float,
    windows_on: int,
    windows_off: int,
    now: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """What removing a condition for good, and what testing it, would each do
    to every objective on the effect's series.

    ``y`` is the effect per window and ``held`` whether the condition held in
    it. ``weight`` is the chance the condition really is a cause. Returns the
    remedy's effects and the test's, in the order the objectives were given.
    Each has ``change`` in the objective's own units (negative is better) and
    ``normalized``, the improvement as a share of what the objective allows.
    """
    remedy: list[dict[str, Any]] = []
    test: list[dict[str, Any]] = []
    if not held.any() or held.all():
        return remedy, test
    share_on = float(held.mean())
    for obj in touched:
        st = obj["status"]
        if obj["kind"] == "budget":
            per_window = (window_seconds / 3600 if obj.get("rate") else 1.0) * obj.get("scale", 1.0)
            harm = y * per_window
            horizon = max((st["period_end"] - now).total_seconds(), 0.0) if "period_end" in st else 0.0
            allowed, unit, to_units = obj["cap"], obj.get("unit") or "units", 1.0
        else:
            harm = _bad(y, obj).astype(float)
            horizon = float(obj.get("window_seconds") or 86400)
            # Counted in seconds outside the bounds.
            allowance = (1 - obj["target"]) if obj["kind"] == "slo" else 1.0
            allowed, unit, to_units = allowance * horizon, "seconds outside its bounds", float(window_seconds)
        # How much worse a window is, on average, when the condition holds.
        gap = float(harm[held].mean() - harm[~held].mean())
        windows = horizon / window_seconds
        base = {
            "objective_id": obj["id"],
            "name": obj["name"],
            "kind": obj["kind"],
            "status": st.get("status", "unknown"),
            "unit": unit,
            "horizon_seconds": int(horizon),
        }
        removed = -weight * share_on * gap * windows * to_units
        remedy.append({**base, "change": removed, "normalized": -removed / allowed if allowed else 0.0})
        # A test holds the condition on in windows where it would mostly have
        # been off, and off where it would sometimes have been on.
        spent = (windows_on * (1 - share_on) - windows_off * share_on) * gap * to_units
        test.append({**base, "change": spent, "normalized": -spent / allowed if allowed else 0.0})
    return remedy, test


def same_rank(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return (
        a["kind"] == b["kind"]
        and a.get("priority") is None
        and b.get("priority") is None
        and a.get("importance") == b.get("importance")
    )


def weigh_remedy(touched: list[dict[str, Any]], found: list[dict[str, Any]]) -> dict[str, Any]:
    """Judge a remedy against the objectives, highest-ranked first.

    Returns whether it may be recommended, how urgent it is (``tier``: 4 a limit
    at risk, 3 a service-level objective at risk, 2 a budget at risk, 1 it saves
    budget, 0 it serves no objective), how much it helps the one that decides
    it, and whether it is a trade only a person should make.
    """
    verdict: dict[str, Any] = {"eligible": True, "tier": 0, "helps": 0.0, "trade": False, "why": None}
    helped: list[dict[str, Any]] = []
    for obj, e in zip(touched, found):
        if e["normalized"] > EPS:
            helped.append(obj)
        elif e["normalized"] < -EPS:
            if not helped:
                # Nothing more important is served by it, so the harm stands.
                return {**verdict, "eligible": False, "why": f"it would work against “{obj['name']}”"}
            if any(same_rank(obj, h) for h in helped):
                verdict["trade"] = True
    urgent = {"limit": 4, "slo": 3, "budget": 2}
    for obj, e in zip(touched, found):
        if e["normalized"] > EPS and e["status"] in ("at_risk", "breached"):
            return {
                **verdict,
                "tier": urgent[obj["kind"]],
                "helps": min(e["normalized"], 1.0),
                "why": obj["name"],
            }
    for obj, e in zip(touched, found):
        if e["normalized"] > EPS and obj["kind"] == "budget":
            return {**verdict, "tier": 1, "helps": min(e["normalized"], 1.0), "why": obj["name"]}
    return verdict


def weigh_test(
    touched: list[dict[str, Any]], found: list[dict[str, Any]], spent: dict[int, float]
) -> dict[str, Any]:
    """Whether a test may spend what it would spend. A limit is never spent, an
    objective in trouble is left alone, and the rest is held to its allowance."""
    for obj, e in zip(touched, found):
        st, cost = obj["status"], e["change"]
        if cost <= 0:
            continue  # the test does this objective no harm
        name = obj["name"]
        if obj["kind"] == "limit":
            if -e["normalized"] > EPS:
                return {"eligible": False, "why": f"it would put the limit “{name}” at risk"}
        elif obj["kind"] == "slo":
            if st.get("status") in ("at_risk", "breached"):
                return {"eligible": False, "why": f"“{name}” is already {st['status'].replace('_', ' ')}"}
            if st.get("remaining_share", 1.0) < 0.5:
                return {"eligible": False, "why": f"“{name}” has less than half its error budget left"}
            left = st.get("test_allowance_seconds", 0.0) - spent.get(obj["id"], 0.0)
            if cost > left:
                return {"eligible": False, "why": f"it would spend more of “{name}” than tests are allowed"}
        elif cost > st.get("remaining", float("inf")):
            return {"eligible": False, "why": f"it would use more than is left of “{name}”"}
    return {"eligible": True, "why": None}

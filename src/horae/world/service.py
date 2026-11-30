"""World models as a site keeps them: declared, fitted, checked and planned over.

Everything here belongs to one site. A model is fitted only on that site's
events and stored in that site's own store.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from horae import signals
from horae.decide import Planner
from horae.forecast.baseline import SeasonalBaseline
from horae.objectives import Objectives
from horae.series import local_times
from horae.store import MetaStore
from horae.world import Data, Mixed, NotFitted, WorldModel
from horae.world import plan as planning
from horae.world.backtest import Z90, backtest, better
from horae.world.linear import LinearWorld

log = logging.getLogger(__name__)

REFIT_AFTER = 86400  # seconds before a model is fitted again
STALE_STEPS = 2  # a plan this many steps old must be made again before it is approved
URGENCY = {"limit": 4, "slo": 3, "budget": 1}


class LeverIn(BaseModel):
    entity: str = Field(min_length=1)
    on: str = "on"
    off: str = "off"


class WorldModelIn(BaseModel):
    """What to predict, from what, and which levers a plan may use."""

    name: str = Field(min_length=1)
    targets: list[str] = Field(
        min_length=1, description="Series to predict; objectives on these are planned for."
    )
    drivers: list[str] = Field(
        default_factory=list, description="Series that affect the targets and cannot be set, such as weather."
    )
    levers: list[LeverIn] = Field(min_length=1, max_length=4)
    step_seconds: int = Field(default=900, ge=60, le=3600)
    horizon_steps: int = Field(default=48, ge=4, le=192)
    history_days: int = Field(default=30, ge=2, le=365)
    dwell_steps: int = Field(default=2, ge=1, description="A lever changes at most once in this many steps.")
    model: Literal["linear", "jepa"] = Field(
        default="linear",
        description="jepa is used only while it predicts better than linear on held-out history.",
    )
    plan: bool = Field(default=True, description="Keep a recommended schedule up to date.")

    @model_validator(mode="after")
    def _check(self) -> WorldModelIn:
        ids = self.targets + self.drivers
        if len(set(ids)) != len(ids):
            raise ValueError("a series can be a target or a driver, once")
        if len({lv.entity for lv in self.levers}) != len(self.levers):
            raise ValueError("a lever can be listed once")
        return self


class ScheduleIn(BaseModel):
    schedule: list[list[int]] | None = Field(
        default=None,
        description="One row per step, one 0 or 1 per lever. Omit to leave the levers alone.",
    )


class Worlds:
    def __init__(
        self,
        meta: MetaStore,
        ctx: signals.Context,
        objectives: Objectives,
        planner: Planner,
        remote: Any = None,
    ):
        self.meta = meta
        self.ctx = ctx
        self.objectives = objectives
        self.planner = planner
        self.remote = remote  # builds a learned model on the GPU machine, if there is one
        self._drivers = SeasonalBaseline()

    # Declaring

    def check(self, spec: dict[str, Any]) -> list[str]:
        """The pack lever behind each of the model's levers. A plan may only use
        what a pack declares a client may set, between exactly its two states."""
        if spec["step_seconds"] % self.ctx.bucket:
            raise ValueError(f"step_seconds must be a multiple of {self.ctx.bucket}")
        found = []
        for lv in spec["levers"]:
            lever = self.planner.lever_for({"kind": "state", "entity": lv["entity"], "state": lv["on"]})
            if lever is None or not lever.actuated or lever.other_state(lv["on"]) != lv["off"]:
                raise ValueError(
                    f"no pack declares a lever a client may switch between {lv['on']} and {lv['off']} "
                    f"for {lv['entity']}"
                )
            found.append(f"{lever.pack}/{lever.id}")
        return found

    def create(self, spec: dict[str, Any]) -> dict[str, Any]:
        self.check(spec)
        return self.meta.get_world_model(self.meta.insert_world_model(spec))

    # Reading the site's history

    def data(self, spec: dict[str, Any], k_lo: int, k_hi: int) -> Data:
        """History on the model's grid over steps [k_lo, k_hi)."""
        per = spec["step_seconds"] // self.ctx.bucket
        lo, hi = k_lo * per, k_hi * per

        def column(signal: dict[str, Any]) -> np.ndarray:
            values, _ = signals.evaluate(signal, self.ctx, lo, hi)
            blocks = values.astype(float).reshape(-1, per)
            known = np.isfinite(blocks)
            total = np.where(known, blocks, 0.0).sum(axis=1)
            return np.where(known.any(axis=1), total / np.maximum(known.sum(axis=1), 1), np.nan)

        def block(columns: list[np.ndarray]) -> np.ndarray:
            return np.column_stack(columns) if columns else np.empty((k_hi - k_lo, 0))

        targets = block([column({"kind": "series", "series": s}) for s in spec["targets"]])
        drivers = block([column({"kind": "series", "series": s}) for s in spec["drivers"]])
        levers = block(
            [column({"kind": "state", "entity": lv["entity"], "state": lv["on"]}) for lv in spec["levers"]]
        )
        # Before a lever's first reported state, its state is not known.
        for i, lv in enumerate(spec["levers"]):
            start = datetime.fromtimestamp(k_lo * spec["step_seconds"], UTC)
            seen = self.ctx.events.state_changes(lv["entity"], start, start + timedelta(days=3660))
            if not seen:
                levers[:, i] = np.nan
            elif seen[0][0] > start:
                levers[: int(seen[0][0].timestamp()) // spec["step_seconds"] - k_lo + 1, i] = np.nan
        return Data(spec["step_seconds"], k_lo, targets, drivers, levers)

    def history(self, spec: dict[str, Any], now: datetime) -> Data:
        k_now = int(now.timestamp()) // spec["step_seconds"]  # the step in progress is left out
        return self.data(spec, k_now - spec["history_days"] * 86400 // spec["step_seconds"], k_now)

    # Fitting and checking

    def fit(self, wm: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Fit the baseline, and the learned model if one is asked for, and
        score each on history it was not fitted on. Returns what to store."""
        spec = wm["spec"]
        data = self.history(spec, now)
        horizon = spec["horizon_steps"]
        report: dict[str, Any] = {"linear": backtest(LinearWorld(), data, horizon)}
        linear = LinearWorld()
        linear.fit(data)  # the stored model uses all the history
        # Where held-out history showed its errors larger than it said, say so from now on.
        linear.widen = np.maximum(np.asarray(report["linear"].get("overconfidence", 1.0)), 1.0)
        params: dict[str, Any] = {"linear": linear.dump()}
        use = [False] * len(spec["targets"])
        if spec["model"] == "jepa":
            if self.remote is None:
                report["jepa"] = {"error": "no world-model server is configured (HORAE_WORLD_URL)"}
            else:
                try:
                    learned = self.remote(None, horizon)
                    report["jepa"] = backtest(learned, data, horizon)
                    use = better(report["jepa"], report["linear"])
                    if any(use):
                        learned.fit(data)
                        params["jepa"] = learned.dump()
                except Exception as e:  # the experiment must never take planning down with it
                    log.warning("the learned world model failed: %s", e)
                    report["jepa"] = {"error": str(e)[:300]}
        report["used"] = {s: "jepa" if u else "linear" for s, u in zip(spec["targets"], use)}
        return {"params": params, "report": report, "fitted_at": now.isoformat()}

    def save_fit(self, model_id: int, fitted: dict[str, Any]) -> dict[str, Any]:
        self.meta.update_world_model(model_id, fitted)
        return self.meta.get_world_model(model_id)

    def model(self, wm: dict[str, Any]) -> WorldModel:
        params, used = wm.get("params") or {}, (wm.get("report") or {}).get("used", {})
        if not params:
            raise NotFitted("this model has not been fitted yet")
        linear = LinearWorld.load(params["linear"])
        learned = [used.get(s) == "jepa" for s in wm["spec"]["targets"]]
        if any(learned) and "jepa" in params and self.remote is not None:
            return Mixed(linear, self.remote(params["jepa"], wm["spec"]["horizon_steps"]), learned)
        return linear

    # Looking ahead

    def outlook(self, wm: dict[str, Any], now: datetime) -> tuple[Data, np.ndarray, np.ndarray, datetime]:
        """Where things stand: recent history, the drivers expected over the
        horizon, each lever's state now, and when the horizon starts."""
        spec = wm["spec"]
        step, horizon = spec["step_seconds"], spec["horizon_steps"]
        data = self.history(spec, now)
        k_now = data.k0 + data.n
        drivers = np.empty((horizon, len(spec["drivers"])))
        if spec["drivers"]:
            times = local_times(data.k0, k_now + horizon, step)
            ahead = self._drivers.forecast(data.drivers.T, times, horizon, step)
            drivers = ahead.median.T
            if not np.isfinite(drivers).all():
                raise NotFitted("a driver has too little history to say what it will do")
        current = np.zeros(len(spec["levers"]))
        for i, lv in enumerate(spec["levers"]):
            seen = self.ctx.events.state_changes(lv["entity"], now, now)
            if not seen or seen[0][1] not in (lv["on"], lv["off"]):
                raise NotFitted(f"the state of {lv['entity']} is not known")
            current[i] = float(seen[0][1] == lv["on"])
        return (
            data.rows(max(data.n - 96, 0), data.n),
            drivers,
            current,
            datetime.fromtimestamp(k_now * step, UTC),
        )

    def goals(self, spec: dict[str, Any]) -> list[planning.Goal]:
        return planning.goals_for(
            self.objectives.list(), spec["targets"], spec["step_seconds"], spec["horizon_steps"]
        )

    def predict(self, wm: dict[str, Any], schedule: list[list[int]] | None, now: datetime) -> dict[str, Any]:
        """What the targets would do under a schedule, or left as they are."""
        spec = wm["spec"]
        recent, drivers, current, start = self.outlook(wm, now)
        chosen = (
            np.tile(current, (len(drivers), 1)) if schedule is None else np.asarray(schedule, dtype=float)
        )
        if chosen.shape != (len(drivers), len(current)):
            raise ValueError(f"a schedule is {len(drivers)} steps of {len(current)} lever settings")
        mean, sd = self.model(wm).predict(recent, drivers, chosen[None])
        goals = self.goals(spec)
        return {
            "start": start.isoformat(),
            "step_seconds": spec["step_seconds"],
            "predicted": _bands(spec["targets"], mean[0], sd),
            "effects": _effects(goals, planning.measure(mean, sd, goals)[0], None, spec),
        }

    def plan(self, wm: dict[str, Any], now: datetime) -> dict[str, Any] | None:
        """The schedule to recommend, as a recommendation, or None if leaving
        things as they are is best."""
        spec = wm["spec"]
        goals = self.goals(spec)
        if not goals:
            return None  # with nothing declared as wanted, there is nothing to plan for
        packs = self.check(spec)
        recent, drivers, current, start = self.outlook(wm, now)
        model = self.model(wm)
        found, rests_on = planning.guarded(
            model, recent, drivers, goals, current, dwell=spec["dwell_steps"], seed=wm["id"]
        )
        if not found.changes:
            return None
        effects = _effects(goals, found.measured, found.left_alone, spec)
        helped = [e for e in effects if e["change"] < 0]
        if not helped:
            return None
        step = spec["step_seconds"]
        steps, state = [], current.copy()
        for h, row in enumerate(found.schedule):
            for i, lv in enumerate(spec["levers"]):
                if row[i] != state[i]:
                    at = start + timedelta(seconds=h * step)
                    steps.append(
                        {"at": at.isoformat(), "entity": lv["entity"], "state": lv["on" if row[i] else "off"]}
                    )
                    state[i] = row[i]
        top = helped[0]
        hours = spec["horizon_steps"] * step / 3600
        names = ", ".join(lv["entity"] for lv in spec["levers"])
        executable = all(
            self.planner.can_be_carried_out(
                self.planner.lever_for({"kind": "state", "entity": lv["entity"], "state": lv["on"]}),
                {"kind": "state", "entity": lv["entity"], "state": lv["on"]},
                now,
            )
            for lv in spec["levers"]
        )
        return {
            "rival_set_id": 0,
            "hypothesis_id": None,
            "kind": "schedule",
            "title": f"Schedule {names} for the next {hours:g} hours",
            "reason": " ".join(e["text"] for e in effects),
            "plan": {
                "world_model_id": wm["id"],
                "model": rests_on,
                "start": start.isoformat(),
                "step_seconds": step,
                "levers": [{**lv, "lever": pack} for lv, pack in zip(spec["levers"], packs)],
                "before": [lv["on" if c else "off"] for lv, c in zip(spec["levers"], current)],
                "schedule": found.schedule.tolist(),
                "steps": steps,
                "predicted": _bands(spec["targets"], found.mean, found.sd),
                "if_left": {
                    s: found.left_mean[:, i].round(4).tolist() for i, s in enumerate(spec["targets"])
                },
                "schedules_tried": found.tried,
            },
            "lever": packs[0],
            "effort": 1,
            "risk": None,
            "expected_information_bits": None,
            "chance_decisive": None,
            "effects": effects,
            "executable": int(executable),
            "score": round(10 * URGENCY[top["kind"]] + min(top["normalized"], 1.0), 4),
            "posterior_at": None,
        }

    def save_plan(self, model_id: int, rec: dict[str, Any] | None) -> dict[str, Any] | None:
        """Keep one open recommendation per model in step with its latest plan."""
        open_ = [
            r
            for r in self.meta.list_recommendations(rival_set_id=0, status="open")
            if r["kind"] == "schedule" and (r["plan"] or {}).get("world_model_id") == model_id
        ]
        if rec is None:
            for r in open_:
                self.meta.update_recommendation(r["id"], {"status": "withdrawn"})
            return None
        if open_:
            self.meta.update_recommendation(open_[0]["id"], rec)
            return self.meta.get_recommendation(open_[0]["id"])
        return self.meta.get_recommendation(self.meta.insert_recommendation(rec))

    def delete(self, model_id: int) -> bool:
        self.save_plan(model_id, None)
        return self.meta.delete_world_model(model_id)

    # Holding a plan to what happened

    def review(self, now: datetime) -> int:
        """For each schedule that was carried out and whose horizon has passed,
        note how close the targets came to what was predicted."""
        reviewed = 0
        for rec in self.meta.list_recommendations(rival_set_id=0, status="done"):
            plan = rec["plan"] or {}
            if rec["kind"] != "schedule" or "realized" in plan:
                continue
            step = plan["step_seconds"]
            start = datetime.fromisoformat(plan["start"])
            horizon = len(plan["schedule"])
            if now < start + timedelta(seconds=(horizon + 1) * step):
                continue
            k0 = int(start.timestamp()) // step
            spec = {"step_seconds": step, "targets": list(plan["predicted"]), "drivers": [], "levers": []}
            seen = self.data(spec, k0, k0 + horizon).targets
            realized = {}
            for i, (series, band) in enumerate(plan["predicted"].items()):
                known = np.isfinite(seen[:, i])
                if not known.any():
                    realized[series] = None
                    continue
                mean, low, high = (np.asarray(band[k])[known] for k in ("mean", "low", "high"))
                actual = seen[known, i]
                realized[series] = {
                    "mean_error": round(float(np.abs(actual - mean).mean()), 4),
                    "inside_90": round(float(((actual >= low) & (actual <= high)).mean()), 3),
                    "steps_known": int(known.sum()),
                }
            self.meta.update_recommendation(rec["id"], {"plan": {**plan, "realized": realized}})
            reviewed += 1
        return reviewed


def _bands(targets: list[str], mean: np.ndarray, sd: np.ndarray) -> dict[str, dict[str, list[float]]]:
    return {
        s: {
            "mean": mean[:, i].round(4).tolist(),
            "low": (mean[:, i] - Z90 * sd[:, i]).round(4).tolist(),
            "high": (mean[:, i] + Z90 * sd[:, i]).round(4).tolist(),
        }
        for i, s in enumerate(targets)
    }


def _effects(
    goals: list[planning.Goal], measured: np.ndarray, left: np.ndarray | None, spec: dict[str, Any]
) -> list[dict[str, Any]]:
    """What a schedule does to each objective over the horizon, in that
    objective's own units, beside what leaving things alone would do."""
    step, horizon = spec["step_seconds"], spec["horizon_steps"] * spec["step_seconds"]
    out = []
    for g, goal in enumerate(goals):
        obj = goal.objective
        if obj["kind"] == "budget":
            unit, to_units, allowed = obj.get("unit") or "units", 1.0, obj["cap"]
        else:
            unit, to_units = "seconds outside its bounds", float(step)
            allowed = (1 - obj["target"]) * obj["window_seconds"] if obj["kind"] == "slo" else float(horizon)
        predicted = float(measured[g] * to_units)
        effect = {
            "objective_id": obj["id"],
            "name": obj["name"],
            "kind": obj["kind"],
            "status": (obj.get("status") or {}).get("status", "unknown"),
            "unit": unit,
            "horizon_seconds": horizon,
            "predicted": round(predicted, 3),
        }
        if left is not None:
            if_left = float(left[g] * to_units)
            change = predicted - if_left
            effect |= {
                "if_left": round(if_left, 3),
                "change": round(change, 3),
                "normalized": round(-change / allowed, 4) if allowed else 0.0,
                "text": _say(obj, predicted, if_left, unit),
            }
        out.append(effect)
    return out


def _say(obj: dict[str, Any], predicted: float, if_left: float, unit: str) -> str:
    if obj["kind"] == "budget":
        diff = predicted - if_left
        if abs(diff) < 1e-9:
            return f"“{obj['name']}” is unaffected."
        return f"Uses {abs(diff):.3g} {unit} {'more' if diff > 0 else 'less'} of “{obj['name']}”."
    what = "its limit" if obj["kind"] == "limit" else "its band"
    return (
        f"“{obj['name']}” is expected outside {what} for {predicted / 60:.0f} minutes, "
        f"against {if_left / 60:.0f} if left alone."
    )

"""World models and planning over them, on a building whose physics is known."""

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import make_settings
from horae.api import create_app
from horae.world import Data, NotFitted
from horae.world import plan as planning
from horae.world.backtest import backtest
from horae.world.linear import LinearWorld

STEP = 900
LOSS = 0.0125  # share of the gap to outdoors closed each step: a 20-hour time constant
RISE = 0.25  # degrees a step of heating adds
BASE, DRAW = 50.0, 1500.0  # watts
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


def building(days=30, seed=0, outdoor_mean=2.0):
    """A room with a thermostat that is sometimes overridden, so that heating
    is not perfectly tied to the temperature. Targets: temperature, power."""
    rng = np.random.default_rng(seed)
    n = days * 86400 // STEP
    k = np.arange(n)
    outdoor = outdoor_mean + 5 * np.sin(2 * np.pi * k * STEP / 86400) + np.cumsum(rng.normal(0, 0.05, n))
    temp, heat = np.empty(n), np.zeros(n)
    t, on = 20.0, 0.0
    for i in range(n):
        if rng.random() < 0.03:
            on = float(rng.random() < 0.5)  # someone, or a test, overrides it
        elif t < 19.5:
            on = 1.0
        elif t > 20.5:
            on = 0.0
        t = t + LOSS * (outdoor[i] - t) + RISE * on + rng.normal(0, 0.03)
        temp[i], heat[i] = t, on
    power = BASE + DRAW * heat + rng.normal(0, 20, n)
    return Data(STEP, 0, np.column_stack([temp, power]), outdoor[:, None], heat[:, None])


def test_the_baseline_recovers_a_known_house():
    data = building()
    model = LinearWorld()
    report = model.fit(data)
    # The room: how fast it loses heat, and what the heater adds.
    assert model.A[0, 0] == pytest.approx(1 - LOSS, abs=0.002)
    assert model.B[0, 0] == pytest.approx(LOSS, abs=0.002)
    assert model.G[0, 0] == pytest.approx(RISE, abs=0.01)
    assert report["noise_sd"][0] == pytest.approx(0.03, abs=0.005)
    # The power reading: a base load plus the heater's draw, with no memory.
    assert model.G[1, 0] == pytest.approx(DRAW, rel=0.01) and abs(model.A[1, 1]) < 0.02
    assert model.c[1] + model.A[1, 0] * 20 == pytest.approx(BASE, abs=15)
    # It survives being stored and read back.
    again = LinearWorld.load(model.dump())
    recent, ahead = data.rows(-1, data.n), np.full((8, 1), 2.0)
    for a, b in zip(
        model.predict(recent, ahead, np.ones((1, 8, 1))), again.predict(recent, ahead, np.ones((1, 8, 1)))
    ):
        assert np.allclose(a, b)
    with pytest.raises(NotFitted):
        LinearWorld().fit(data.rows(0, 40))
    with pytest.raises(NotFitted):
        LinearWorld().predict(recent, ahead, np.ones((1, 8, 1)))


def test_predictions_beat_assuming_no_change_and_their_spread_is_honest():
    coverage = []
    for seed in range(5):
        found = backtest(LinearWorld(), building(seed=seed), horizon=48)
        assert found["origins"] > 30
        # Twelve hours ahead, far better than assuming the room stays as it is.
        assert found["rmse"][0] < 0.5 * found["rmse_unchanged"][0]
        assert found["rmse_at"]["1"][0] < found["rmse_at"]["48"][0]  # and less sure further out
        coverage.append(found["coverage_90"][0])
    # The truth falls inside the 90% interval about 90% of the time.
    assert 0.85 < np.mean(coverage) < 0.95

    # A model with gaps in its history is fitted on what is known, not on guesses.
    gappy = building(seed=1)
    gappy.targets[500:560] = np.nan
    assert backtest(LinearWorld(), gappy, horizon=48)["fit"]["steps_used"] < gappy.n * 0.75 - 60


def objective(kind, series, **more):
    base = {"id": len(more) + hash(kind) % 97, "name": kind, "kind": kind, "series": series, "enabled": True}
    return {**base, "importance": "comfort", "priority": None, **more}


TARGETS = ["reading:sensor.room", "reading:sensor.power"]
FREEZE = objective("limit", TARGETS[0], min=0.0)
COMFORT = objective("slo", TARGETS[0], min=19.0, max=22.0, target=0.9, window_seconds=7 * 86400)
ENERGY = objective("budget", TARGETS[1], cap=300.0, period="month", rate=True, scale=0.001, unit="kWh")


def fitted():
    data = building()
    model = LinearWorld()
    model.fit(data)
    return model, data


def start_at(data, temp):
    recent = data.rows(-1, data.n)
    recent.targets[:] = [temp, BASE]
    return recent


def test_the_planner_ranks_by_objectives_and_never_sums_them():
    model, data = fitted()
    cold = np.full((24, 1), -15.0)  # six hours of hard frost

    def best(goals, temp, drivers=cold, current=(0.0,), dwell=2):
        goals = planning.goals_for(goals, TARGETS, STEP, len(drivers))
        return planning.plan(model, start_at(data, temp), drivers, goals, np.array(current), dwell=dwell)

    # With only energy to save, nothing is worth heating for.
    saving = best([ENERGY], 3.0)
    assert saving.schedule.sum() == 0 and not saving.changes

    # A room heading for freezing is heated, whatever the budget says: a limit is not traded.
    freezing = best([ENERGY, FREEZE], 1.5)
    assert freezing.changes and freezing.schedule.sum() > 0
    assert planning.outside(freezing.mean[:, 0], freezing.sd[:, 0], FREEZE).max() < planning.NEGLIGIBLE
    assert planning.outside(freezing.left_mean[:, 0], freezing.sd[:, 0], FREEZE).max() > 0.5
    # ...but no more than keeping clear of the limit takes.
    assert freezing.schedule.sum() < 24
    limit, energy = (g.objective["kind"] for g in freezing.goals)
    assert (limit, energy) == ("limit", "budget")  # ranked, whatever order they were given in
    assert freezing.measured[1] > freezing.left_alone[1] and freezing.left_alone[0] > freezing.measured[0]

    # Comfort is kept within what it is allowed to miss, for the least energy.
    mild = np.full((24, 1), 5.0)
    comfy = best([COMFORT, ENERGY], 19.6, mild)
    out = planning.outside(comfy.mean[:, 0], comfy.sd[:, 0], COMFORT).sum()
    assert out <= comfy.goals[0].allowed + planning.SLO_GRAIN
    always_on = planning.measure(*model.predict(start_at(data, 19.6), mild, np.ones((1, 24, 1))), comfy.goals)
    assert 0 < comfy.schedule.sum() < 24 and comfy.measured[1] < always_on[0, 1]
    # With its allowance for the window already spent, it is held more strictly, and that costs energy.
    spent = {**COMFORT, "status": {"remaining_share": 0.0}}
    strict = best([spent, ENERGY], 19.6, mild)
    assert strict.goals[0].allowed == 0 and strict.schedule.sum() >= comfy.schedule.sum()

    # A warm day: the heater is on, nothing needs it, so the plan is to turn it off.
    warm = best([COMFORT, ENERGY], 21.0, np.full((24, 1), 21.0), current=(1.0,))
    assert warm.schedule.sum() == 0 and warm.changes


def test_the_search_finds_what_trying_everything_finds(monkeypatch):
    model, data = fitted()
    rng = np.random.default_rng(3)
    agreed = 0
    for trial in range(12):
        drivers = rng.uniform(-10, 12, (12, 1)).repeat(1, axis=0)
        temp = rng.uniform(17, 23)
        goals = planning.goals_for([COMFORT, ENERGY, FREEZE], TARGETS, STEP, 12)
        args = (model, start_at(data, temp), drivers, goals, np.array([0.0]))
        monkeypatch.setattr(planning, "EXHAUSTIVE", 12)
        exact = planning.plan(*args)
        assert exact.tried == 2**12 + 2
        monkeypatch.setattr(planning, "EXHAUSTIVE", 0)
        found = planning.plan(*args, seed=trial)
        same = planning.keys(
            np.stack([exact.measured, found.measured]),
            np.array([np.abs(np.diff(np.r_[0, p.schedule[:, 0]])).sum() for p in (exact, found)]),
            goals,
        )
        agreed += bool((same[0] == same[1]).all())
        assert tuple(same[1][:3]) == tuple(same[0][:3])  # never worse on any objective
    assert agreed >= 10


def test_a_house_that_is_fine_is_left_alone():
    """The planner's false alarms: how often it proposes a change when the best
    thing is to do nothing."""
    model, data = fitted()
    rng = np.random.default_rng(11)
    proposed = 0
    for _ in range(200):
        # Mild weather and a room well inside its band, with the heater off.
        drivers = rng.uniform(19.5, 21.5, (48, 1))
        goals = planning.goals_for([COMFORT, ENERGY, FREEZE], TARGETS, STEP, 48)
        found = planning.plan(
            model, start_at(data, rng.uniform(20, 21)), drivers, goals, np.array([0.0]), dwell=4
        )
        proposed += found.changes
    assert proposed == 0


def events_of(data, end):
    """The synthetic building as events ending at ``end``."""
    # On the model's grid, so that the test does not depend on the minute it is run in.
    end = datetime.fromtimestamp(int(end.timestamp()) // STEP * STEP, UTC)
    first = end - timedelta(seconds=data.n * STEP)
    out, last = [], None
    for i in range(data.n):
        t = (first + timedelta(seconds=i * STEP + 60)).isoformat()
        temp, power = data.targets[i]
        out.append({"time": t, "source": "t", "entity": "sensor.room", "value": float(temp)})
        out.append({"time": t, "source": "t", "entity": "sensor.power", "value": float(power)})
        out.append({"time": t, "source": "t", "entity": "sensor.outdoor", "value": float(data.drivers[i, 0])})
        if data.levers[i, 0] != last:
            last = data.levers[i, 0]
            at = (first + timedelta(seconds=i * STEP)).isoformat()
            out.append(
                {"time": at, "source": "t", "entity": "switch.heater", "state": "on" if last else "off"}
            )
    return out


def test_a_schedule_is_planned_approved_and_carried_out_like_any_other_plan(tmp_path):
    now = datetime.now(UTC)
    settings = make_settings(tmp_path, actions="approve", tokens=frozenset({"me:owner-token", "ha:ha-token"}))
    me, ha = {"Authorization": "Bearer owner-token"}, {"Authorization": "Bearer ha-token"}
    data = building(days=20, seed=4, outdoor_mean=5.0)
    data.levers[-4:] = 0.0  # the heating has been off for an hour on a cold day
    for i in range(data.n - 4, data.n):
        data.targets[i, 0] = data.targets[i - 1, 0] + LOSS * (data.drivers[i, 0] - data.targets[i - 1, 0])
        data.targets[i, 1] = BASE
    spec = {
        "name": "Living room",
        "targets": ["reading:sensor.room", "reading:sensor.power"],
        "drivers": ["reading:sensor.outdoor"],
        "levers": [{"entity": "switch.heater"}],
        "horizon_steps": 24,
    }
    with TestClient(create_app(settings)) as c:
        stored = 0
        events = events_of(data, now.replace(second=0, microsecond=0) - timedelta(seconds=STEP))
        for i in range(0, len(events), 5000):
            stored += c.post("/v1/backfill", json={"events": events[i : i + 5000]}, headers=ha).json()[
                "stored"
            ]
        assert stored == len(events)

        # A lever no pack lets a client set cannot be planned over.
        bad = {**spec, "levers": [{"entity": "climate.main", "on": "heat", "off": "off"}]}
        refused = c.post("/v1/world-models", json=bad, headers=me)
        assert refused.status_code == 422 and "no pack declares" in refused.json()["detail"]

        made = c.post("/v1/world-models", json=spec, headers=me)
        assert made.status_code == 201, made.text
        wm = made.json()
        report = wm["report"]["linear"]
        assert wm["fitted"] and "linear" in wm["report"] and "params" not in wm
        assert report["rmse"][0] < 0.5 * report["rmse_unchanged"][0]
        assert report["fit"]["lever_effect"][0][0] == pytest.approx(RISE, abs=0.08)

        assert c.get("/v1/health", headers=me).json()["world_models"] == {"Living room": "fitted"}
        # With nothing declared as wanted, there is nothing to plan for.
        assert c.post(f"/v1/world-models/{wm['id']}/plan", headers=me).json()["leave_as_is"] is True
        comfort = {**COMFORT, "name": "Living room comfort"}
        energy = {**ENERGY, "name": "Heating energy"}
        for objective_ in (comfort, energy):
            body = {k: v for k, v in objective_.items() if k not in ("id", "priority")}
            assert c.post("/v1/objectives", json=body, headers=me).status_code == 201

        # Left alone, the room drifts out of its band; the prediction says so.
        left = c.post(f"/v1/world-models/{wm['id']}/predict", headers=me).json()
        band = left["predicted"]["reading:sensor.room"]
        assert band["mean"][-1] < 19 and band["low"][-1] < band["mean"][-1] < band["high"][-1]
        assert left["effects"][0]["kind"] == "slo" and left["effects"][0]["predicted"] > 3600

        planned = c.post(f"/v1/world-models/{wm['id']}/plan", headers=me).json()
        rec = planned["recommendation"]
        assert rec["kind"] == "schedule" and rec["status"] == "open" and rec["executable"] is False
        plan = rec["plan"]
        assert plan["before"] == ["off"] and plan["steps"][0]["state"] == "on"
        comfort_effect, energy_effect = rec["effects"]
        assert comfort_effect["change"] < 0 < energy_effect["change"]  # comfort kept, at a cost in energy
        assert "Living room comfort" in rec["reason"] and "Heating energy" in rec["reason"]
        # Planning again keeps the one recommendation up to date instead of adding another.
        again = c.post(f"/v1/world-models/{wm['id']}/plan", headers=me).json()["recommendation"]
        assert again["id"] == rec["id"]
        assert [r["id"] for r in c.get("/v1/recommendations", headers=me).json()] == [rec["id"]]

        # It goes through the same gate as every plan: a connector that can, and a person who approves.
        approve = f"/v1/recommendations/{rec['id']}/approve"
        seen = {"start": plan["start"]}
        assert "no connector in touch" in c.post(approve, json=seen, headers=me).json()["detail"]
        caps = {
            "system": "t",
            "parts": ["actions"],
            "capabilities": [{"operation": "set_state", "entities": ["switch.*"]}],
        }
        c.post("/v1/connectors", json=caps, headers=ha)
        assert c.get(f"/v1/recommendations/{rec['id']}", headers=me).json()["executable"] is True
        # The person must say which plan they looked at, since it is made again as things change.
        assert "say which plan" in c.post(approve, headers=me).json()["detail"]
        other = {"start": (datetime.fromisoformat(plan["start"]) - timedelta(seconds=STEP)).isoformat()}
        assert c.post(approve, json=other, headers=me).status_code == 409
        approved = c.post(approve, json=seen, headers=me)
        assert approved.status_code == 200, approved.text
        actions = approved.json()["actions"]
        assert actions[0]["kind"] == "schedule" and {a["kind"] for a in actions} <= {"schedule", "restore"}
        assert len(actions) == len(plan["steps"]) + (plan["steps"][-1]["state"] != "off")
        assert actions[-1]["operation"]["state"] == "off"  # ends as it began

        (due,) = c.get("/v1/actions", params={"due": True}, headers=ha).json()
        assert due["operation"] == {"operation": "set_state", "entity": "switch.heater", "state": "on"}
        c.post(f"/v1/actions/{due['id']}/claim", headers=ha)
        done = c.post(
            f"/v1/actions/{due['id']}/result",
            headers=ha,
            json={"outcome": "succeeded", "previous_state": "off"},
        )
        assert done.json()["status"] == "succeeded"
        # Cancelling drops what is left and puts the heater back.
        cancelled = c.post(f"/v1/recommendations/{rec['id']}/cancel", headers=me).json()
        assert cancelled["recommendation"]["status"] == "cancelled"
        kinds = [(a["kind"], a["status"]) for a in cancelled["actions"]]
        assert ("restore", "approved") in kinds and ("schedule", "approved") not in kinds

        # A schedule that ran is held to what it predicted, once its horizon has passed.
        rt = c.app.state.runtime
        k0 = int(now.timestamp()) // STEP - 30
        was = data.targets[-29:-5, 0]  # what the room then did, over the plan's 24 steps
        past = {
            "start": datetime.fromtimestamp(k0 * STEP, UTC).isoformat(),
            "step_seconds": STEP,
            "schedule": [[0]] * 24,
            "predicted": {
                "reading:sensor.room": {
                    "mean": (was + 0.1).tolist(),
                    "low": (was - 0.4).tolist(),
                    "high": (was + 0.6).tolist(),
                }
            },
        }
        stored = {k: v for k, v in rec.items() if k != "decider"}
        ran = rt.meta.insert_recommendation({**stored, "id": None, "status": "done", "plan": past})
        assert rt.worlds.review(now) == 1 and rt.worlds.review(now) == 0
        realized = rt.meta.get_recommendation(ran)["plan"]["realized"]["reading:sensor.room"]
        assert 0.05 < realized["mean_error"] < 0.2 and realized["inside_90"] > 0.9

        assert c.delete(f"/v1/world-models/{wm['id']}", headers=me).status_code == 204
        assert c.get("/v1/world-models", headers=me).json() == []

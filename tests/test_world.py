"""World models and planning over them, on a building whose physics is known."""

import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.worker.app import create_worker_app
from horae.world import Data, Mixed, NotFitted
from horae.world import plan as planning
from horae.world.backtest import backtest, better
from horae.world.linear import LinearWorld
from horae.world.remote import RemoteWorld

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

    # A challenger earns its place target by target, and only where it is clearly better.
    base = {"origins": 9, "rmse": [1.0, 1.0]}
    assert better({"origins": 9, "rmse": [0.8, 1.2]}, base) == [True, False]
    assert better({"origins": 9, "rmse": [0.99, 1.0]}, base) == [False, False]
    assert better({"origins": 0}, base) == [False, False]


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


class SaysAllIsWell:
    """A learned model that is wrong in the planner's favour: the room stays warm whatever is done."""

    name, context = "learned", 1

    def predict(self, recent, drivers, schedules):
        p, h, _ = schedules.shape
        mean = np.dstack([np.full((p, h), 20.0), BASE + DRAW * schedules[:, :, 0]])
        return mean, np.full((h, 2), 0.1)


def test_a_limit_is_never_left_to_a_learned_model_alone():
    model, data = fitted()
    cold = np.full((24, 1), -15.0)
    goals = planning.goals_for([ENERGY, FREEZE], TARGETS, STEP, 24)
    mixed = Mixed(model, SaysAllIsWell(), [True, True])
    args = (start_at(data, 1.5), cold, goals, np.array([0.0]))
    # Trusted alone, the learned model would let the room freeze to save energy.
    assert planning.plan(mixed, *args, dwell=2).schedule.sum() == 0
    # Put to the baseline as well, its plan is thrown out and the baseline's used.
    found, rests_on = planning.guarded(mixed, *args, dwell=2)
    assert rests_on == "linear" and found.schedule.sum() > 0
    # Where the two agree about the limit, the learned model's plan stands.
    mild = (start_at(data, 20.0), np.full((24, 1), 10.0), goals, np.array([0.0]))
    assert planning.guarded(mixed, *mild, dwell=2)[1] == "linear+learned"
    # If the learned model cannot be reached, the baseline stands in.
    broken = Mixed(model, RemoteWorld("http://127.0.0.1:9", params={"context": 1}, timeout=2), [True, True])
    on = np.ones((1, 24, 1))
    assert np.allclose(broken.predict(*args[:2], on)[0], model.predict(*args[:2], on)[0])
    assert broken.fell_back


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
        assert wm["fitted"] and set(wm["report"]["used"].values()) == {"linear"} and "params" not in wm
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


GAIN = 0.45  # degrees a step, at full output


def heat_pump_house(days=30, seed=0):
    """A building the baseline cannot fit: its heat pump gives less heat the colder it is outside."""
    rng = np.random.default_rng(seed)
    n = days * 86400 // STEP
    k = np.arange(n)
    outdoor = 3 + 6 * np.sin(2 * np.pi * k * STEP / 86400) + np.cumsum(rng.normal(0, 0.05, n))
    temp, heat = np.empty(n), np.zeros(n)
    t, on = 20.0, 0.0
    for i in range(n):
        if rng.random() < 0.03:
            on = float(rng.random() < 0.5)
        elif t < 19.5:
            on = 1.0
        elif t > 20.5:
            on = 0.0
        t = t + LOSS * (outdoor[i] - t) + output(outdoor[i]) * on + rng.normal(0, 0.03)
        temp[i], heat[i] = t, on
    power = BASE + DRAW * heat + rng.normal(0, 20, n)
    return Data(STEP, 0, np.column_stack([temp, power]), outdoor[:, None], heat[:, None])


def output(outdoor):
    return GAIN * np.clip((outdoor + 10) / 20, 0.15, 1.0)


class KnowsThePump:
    """Stands in for a learned model on the GPU machine: it has the heat pump
    right, which the baseline cannot, and is poor at the power reading."""

    name = "physics"

    def fit(self, targets, drivers, levers, context, horizon):
        if len(targets) < 100:
            raise ValueError("too little history")
        return {"context": context, "horizon": horizon}, {"windows_used": len(targets)}

    def predict(self, params, recent, future_drivers, schedules):
        p, h, _ = schedules.shape
        mean = np.empty((p, h, 2))
        t = np.full(p, recent[-1, 0])
        for k in range(h):
            out = future_drivers[k, 0]
            t = t + LOSS * (out - t) + output(out) * schedules[:, k, 0]
            mean[:, k, 0] = t
        mean[:, :, 1] = 400.0
        return mean, np.tile([0.03 * np.sqrt(np.arange(1, h + 1)), np.full(h, 300.0)], 1).T


def test_a_learned_model_is_used_only_for_what_it_predicts_better(tmp_path, monkeypatch):
    monkeypatch.setenv("HORAE_WORKER_MODEL", "none")
    worker = create_worker_app(token="w-token", world=KnowsThePump())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(worker, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}"
    try:
        data = heat_pump_house()
        learned = RemoteWorld(url, "w-token", horizon=24)
        baseline, challenger = backtest(LinearWorld(), data, 24), backtest(learned, data, 24)
        # The baseline is beaten on temperature, and is surer of itself than it should be.
        assert challenger["rmse"][0] < 0.6 * baseline["rmse"][0] and baseline["overconfidence"][0] > 1.1
        assert better(challenger, baseline) == [True, False]  # but not on power

        # The same choice, made by a site about its own history.
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        settings = make_settings(tmp_path, world_url=url, world_token="w-token")
        spec = {
            "name": "Living room",
            "targets": TARGETS,
            "drivers": ["reading:sensor.outdoor"],
            "levers": [{"entity": "switch.heater"}],
            "horizon_steps": 24,
            "model": "jepa",
            "plan": False,
        }
        with TestClient(create_app(settings), headers=AUTH) as c:
            events = events_of(data, now - timedelta(seconds=STEP))
            for i in range(0, len(events), 5000):
                c.post("/v1/backfill", json={"events": events[i : i + 5000]})
            wm = c.post("/v1/world-models", json=spec).json()
            assert wm["report"]["used"] == {TARGETS[0]: "jepa", TARGETS[1]: "linear"}
            assert wm["report"]["jepa"]["rmse"][0] < wm["report"]["linear"]["rmse"][0]
            ahead = c.post(f"/v1/world-models/{wm['id']}/predict").json()["predicted"]
            # Power comes from the baseline (the stand-in would say a flat 400).
            assert abs(ahead[TARGETS[1]]["mean"][0] - 400) > 100
            mixed = ahead[TARGETS[0]]["mean"]

            # If the GPU machine goes away, the baseline stands in and planning carries on.
            server.should_exit = True
            thread.join(timeout=10)
            alone = c.post(f"/v1/world-models/{wm['id']}/predict")
            assert alone.status_code == 200 and alone.json()["predicted"][TARGETS[0]]["mean"] != mixed
    finally:
        server.should_exit = True
        thread.join(timeout=10)

    # A site that asks for the learned model with no server configured keeps the baseline.
    with TestClient(create_app(make_settings(tmp_path / "b")), headers=AUTH) as c:
        events = events_of(building(days=10), now - timedelta(seconds=STEP))
        for i in range(0, len(events), 5000):
            c.post("/v1/backfill", json={"events": events[i : i + 5000]})
        wm = c.post("/v1/world-models", json=spec).json()
        assert set(wm["report"]["used"].values()) == {"linear"} and "error" in wm["report"]["jepa"]


def test_the_jepa_learns_a_house(monkeypatch):
    """Needs PyTorch, which only the GPU machine's image carries."""
    pytest.importorskip("torch")
    from horae.worker.jepa import Jepa, TooLittle

    data = building(days=12)
    jepa = Jepa(epochs=40)
    params, report = jepa.fit(data.targets, data.drivers, data.levers, context=8, horizon=16)
    assert report["windows_used"] > 500 and np.isfinite(report["final_loss"])
    assert isinstance(params["weights"], str) and np.shape(params["sd"]) == (16, 2)
    recent = np.hstack([data.targets, data.drivers, data.levers])[-8:]
    ahead = np.full((16, 1), 2.0)
    both = np.stack([np.ones((16, 1)), np.zeros((16, 1))])
    mean, sd = jepa.predict(params, recent, ahead, both)
    assert mean.shape == (2, 16, 2) and sd.shape == (16, 2) and (np.diff(sd, axis=0) >= 0).all()
    # It has learned what the heater does: warmer and drawing more with it on.
    # (Hours with the heater off in the cold are rare in its history, and it shows:
    # the gap it predicts in power is well short of the true 1500.)
    assert mean[0, -1, 0] > mean[1, -1, 0] + 1.0 and mean[0, :, 1].mean() > mean[1, :, 1].mean() + 400
    # Weights are plain arrays, and a later request with them gives the same answer.
    assert np.allclose(Jepa().predict(params, recent, ahead, both)[0], mean, atol=1e-4)

    # Asked again with the same weights, as planning does many times, the model
    # is not unpacked and built again; other weights get their own.
    import horae.worker.jepa as module

    unpacked = []
    real = module._unpack
    monkeypatch.setattr(module, "_unpack", lambda text: unpacked.append(1) or real(text))
    fresh = Jepa()
    for _ in range(5):
        again, _ = fresh.predict(params, recent, ahead, both)
    assert len(unpacked) == 1 and np.allclose(again, mean, atol=1e-4)
    other = {**params, "weights": params["weights"][:-4] + params["weights"][-4:]}  # same text, same entry
    fresh.predict(other, recent, ahead, both)
    assert len(unpacked) == 1
    for i in range(module.CACHED_MODELS + 2):  # a bounded number are kept
        changed, _ = Jepa(epochs=1, seed=i).fit(
            data.targets[:400], data.drivers[:400], data.levers[:400], context=8, horizon=16
        )
        fresh.predict(changed, recent, ahead, both)
    assert len(fresh._cache) == module.CACHED_MODELS

    # The held-out check rolls every stretch out at once, and gets what one at a time would.
    one_at_a_time = np.stack(
        [
            fresh._roll(params, recent[-8:], ahead, both[:1])[0],
            fresh._roll(params, recent[-8:], ahead, both[1:])[0],
        ]
    )
    together = fresh._roll_many(params, np.stack([recent[-8:]] * 2), np.stack([ahead] * 2), both)
    assert np.allclose(one_at_a_time, together, atol=1e-5)
    with pytest.raises(TooLittle):
        jepa.fit(data.targets[:60], data.drivers[:60], data.levers[:60], context=8, horizon=16)

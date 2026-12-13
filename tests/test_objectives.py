from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae import objectives as goals
from horae import packs, signals
from horae.api import create_app
from horae.belief.service import Beliefs
from horae.decide import Planner
from horae.objectives import ObjectiveIn, Objectives
from horae.store import EventStore, MetaStore
from test_belief import ev

BUCKET = 300
T0 = datetime(2026, 11, 2, tzinfo=UTC)  # a Monday
NOW = T0 + timedelta(days=2)  # Wednesday 00:00
AT = NOW - timedelta(seconds=1)  # when status is asked for: the last bucket is the one just filled


def spec(**fields):
    return ObjectiveIn(**fields).model_dump(mode="json")


@pytest.fixture
def world(tmp_path):
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    yield events, meta, Objectives(meta, signals.Context(events, meta, BUCKET))
    events.close()
    meta.close()


def readings(entity, values, end=NOW, step=BUCKET):
    """One reading per bucket, the last one in the bucket before ``end``."""
    start = end - timedelta(seconds=step * len(values))
    return [
        ev(start + timedelta(seconds=step * i + 10), entity, value=float(v))
        for i, v in enumerate(values)
        if v is not None
    ]


def test_declarations_are_checked():
    for bad in (
        {"name": "x", "kind": "limit", "series": "reading:a"},  # no bound
        {"name": "x", "kind": "slo", "series": "reading:a", "min": 1},  # no target or window
        {"name": "x", "kind": "slo", "target": 0.9, "window_seconds": 3600},  # nothing to judge
        {"name": "x", "kind": "budget", "series": "reading:a", "cap": 5},  # no period
        {"name": "x", "kind": "slo", "series": "reading:a", "min": 1, "target": 1.5, "window_seconds": 3600},
    ):
        with pytest.raises(ValueError):
            ObjectiveIn(**bad)


def test_limit_status(world):
    events, meta, goals_ = world
    events.insert(
        readings("sensor.hall", [70.0] * 24)
        + readings("sensor.attic", np.linspace(46, 40, 24))  # falling half a degree an hour... per bucket
        + readings("sensor.cellar", [40.0] * 20 + [31.0] * 4),
        dedupe=False,
    )
    make = lambda series: goals_.create(
        spec(name=series, kind="limit", series=series, min=32, importance="protect"), AT
    )
    assert make("reading:sensor.hall")["status"]["status"] == "ok"
    attic = make("reading:sensor.attic")["status"]
    # Falling about a quarter of a degree a bucket with eight degrees to go:
    # it reaches freezing in under three hours.
    assert attic["status"] == "at_risk" and 2 * 3600 < attic["projected_breach_seconds"] < 3 * 3600
    assert np.isclose(attic["margin"], 8.0)
    cellar = make("reading:sensor.cellar")["status"]
    assert cellar["status"] == "breached" and cellar["violated_seconds_24h"] == 4 * BUCKET
    assert make("reading:sensor.nowhere")["status"] == {"status": "unknown"}
    # A pattern covers every room, and reports the worst of them.
    every = make("reading:sensor.*")["status"]
    assert every["status"] == "breached" and every["series"] == "reading:sensor.cellar"


def test_slo_status_counts_gaps_as_unknown(world):
    events, meta, goals_ = world
    day = [70.0] * 288
    for i in range(100, 105):
        day[i] = 75.0  # five buckets too warm
    for i in range(200, 230):
        day[i] = None  # thirty with no data at all
    events.insert(readings("sensor.hall", day), dedupe=False)
    events.insert([ev(NOW - timedelta(hours=12), "binary_sensor.occupied", state="on")], dedupe=False)
    band = dict(kind="slo", series="reading:sensor.hall", min=68, max=72, window_seconds=86400)

    st = goals_.create(spec(name="comfort", target=0.95, **band), AT)["status"]
    # The six-hour carry-forward of a reading covers the gap, so nothing is unknown
    # here; the five warm buckets are the only misses.
    assert st["status"] == "ok" and st["bad_seconds"] == 5 * BUCKET
    assert np.isclose(st["compliance"], 283 / 288)
    assert np.isclose(st["error_budget_seconds"], 0.05 * 288 * BUCKET)
    assert np.isclose(st["test_allowance_seconds"], 0.1 * 0.05 * 86400)
    assert st["burn_rate_1h"] == 0 and st["unknown_seconds"] == 0

    strict = goals_.create(spec(name="strict", target=0.99, **band), AT)["status"]
    assert strict["status"] == "breached" and strict["remaining_seconds"] < 0

    # Only the hours the space was occupied count: the warm spell was before that.
    gated = goals_.create(
        spec(
            name="when occupied",
            target=0.99,
            when=[{"kind": "state", "entity": "binary_sensor.occupied", "state": "on"}],
            **band,
        ),
        AT,
    )["status"]
    assert gated["status"] == "ok" and gated["counted_seconds"] == 12 * 3600 and gated["bad_seconds"] == 0


def test_slo_gap_beyond_carry_forward_is_unknown_and_burn_rate(world):
    events, meta, goals_ = world
    day = [70.0] * 100 + [None] * 100 + [70.0] * 76 + [80.0] * 12  # a long silence, then an hour too warm
    events.insert(readings("sensor.hall", day), dedupe=False)
    st = goals_.create(
        spec(
            name="c",
            kind="slo",
            series="reading:sensor.hall",
            min=68,
            max=72,
            target=0.9,
            window_seconds=86400,
        ),
        AT,
    )["status"]
    # Readings are carried forward for six hours (72 buckets); the rest of the gap is unknown.
    assert st["unknown_seconds"] == 28 * BUCKET and st["counted_seconds"] == 260 * BUCKET
    assert st["burn_rate_1h"] == pytest.approx(10.0) and st["burn_rate_6h"] == pytest.approx(12 / 72 / 0.1)
    assert st["status"] == "at_risk"  # burning fast on both views, though not yet over


def test_signal_slo_and_budget(world):
    events, meta, goals_ = world
    events.insert(
        [
            ev(NOW - timedelta(hours=20), "sensor.x", state="ok"),
            ev(NOW - timedelta(hours=3), "sensor.x", state="unavailable"),
            ev(NOW - timedelta(hours=2), "sensor.x", state="ok"),
        ]
        + readings("sensor.power", [1000.0] * (2 * 288)),  # a kilowatt since Monday
        dedupe=False,
    )
    up = goals_.create(
        spec(
            name="up",
            kind="slo",
            signal={"kind": "state", "entity": "sensor.x", "state": "unavailable"},
            good_when=False,
            target=0.99,
            window_seconds=86400,
            importance="available",
        ),
        AT,
    )["status"]
    assert up["status"] == "breached" and up["bad_seconds"] == pytest.approx(3600, abs=BUCKET)

    energy = dict(
        kind="budget", series="reading:sensor.power", period="week", rate=True, scale=0.001, unit="kWh"
    )
    ok = goals_.create(spec(name="roomy", cap=500, **energy), AT)["status"]
    assert ok["status"] == "ok" and ok["spent"] == pytest.approx(48.0, abs=0.2)
    assert ok["projected"] == pytest.approx(168.0, abs=1.0) and ok["period_start"] == T0
    assert goals_.create(spec(name="tight", cap=100, **energy), AT)["status"]["status"] == "at_risk"
    assert goals_.create(spec(name="blown", cap=40, **energy), AT)["status"]["status"] == "breached"

    # Ranked: the availability objective outranks every budget, however healthy.
    assert [o["name"] for o in goals_.list()][0] == "up"
    assert {o["kind"] for o in goals_.list()[1:]} == {"budget"}


def test_ranking_is_most_conservative_first():
    make = lambda i, **f: {"id": i, "priority": None, "importance": "comfort", "target": None, **f}
    objs = [
        make(1, kind="budget"),
        make(2, kind="slo", target=0.9),
        make(3, kind="slo", target=0.99),
        make(4, kind="slo", target=0.9, importance="protect"),
        make(5, kind="limit"),
        make(6, kind="slo", target=0.5, priority=1),
    ]
    order = [o["id"] for o in sorted(objs, key=goals.rank_key)]
    # Limits, then service-level objectives (an explicit priority first, then by
    # what a miss costs, then the stricter target), then budgets.
    assert order == [5, 6, 4, 3, 2, 1]
    left = lambda share: {"remaining_share": share}
    a, b = make(7, kind="slo", target=0.9), make(8, kind="slo", target=0.9)
    assert goals.rank_key(b, left(0.1)) < goals.rank_key(a, left(0.8))  # less budget left ranks first


def touched(kind, status="ok", **f):
    base = {
        "id": f.pop("id", 1),
        "name": f.pop("name", kind),
        "kind": kind,
        "priority": None,
        "importance": "comfort",
        "status": {"status": status, **f.pop("st", {})},
    }
    return {**base, **f}


def test_effects_and_weighing():
    rng = np.random.default_rng(0)
    held = np.arange(400) % 4 == 0  # the condition holds a quarter of the time
    y = np.where(held, 400.0, 300.0) + rng.normal(0, 5, 400)  # watts, hourly
    budget = touched(
        "budget",
        cap=100.0,
        rate=True,
        scale=0.001,
        unit="kWh",
        st={"period_end": NOW + timedelta(days=5), "remaining": 60.0},
    )
    remedy, test = goals.effects([budget], y, held, 3600, 1.0, 3, 3, NOW)
    # Removing a 100 W load that runs a quarter of the time, for five days: 3 kWh.
    assert remedy[0]["change"] == pytest.approx(-3.0, abs=0.1) and remedy[0]["unit"] == "kWh"
    assert remedy[0]["normalized"] == pytest.approx(0.03, abs=0.002)
    # The test holds it on for three hours it would mostly have been off, and
    # off for three it would sometimes have been on: a net 0.15 kWh.
    assert test[0]["change"] == pytest.approx(0.15, abs=0.01)
    assert goals.effects([budget], y, np.zeros(400, bool), 3600, 1.0, 3, 3, NOW) == ([], [])

    saves = goals.weigh_remedy([budget], remedy)
    assert saves["eligible"] and saves["tier"] == 1 and saves["why"] == "budget"
    pressed = [{**budget, "status": {**budget["status"], "status": "at_risk"}}]
    remedy2, _ = goals.effects(pressed, y, held, 3600, 1.0, 3, 3, NOW)
    assert goals.weigh_remedy(pressed, remedy2)["tier"] == 2

    # A band objective: the condition pushes the series out of it.
    slo = touched(
        "slo",
        id=2,
        name="band",
        max=350.0,
        target=0.9,
        window_seconds=7 * 86400,
        st={"remaining_share": 0.9, "test_allowance_seconds": 6048.0},
    )
    r, t = goals.effects([slo], y, held, 3600, 0.5, 3, 3, NOW)
    assert r[0]["change"] == pytest.approx(-0.5 * 0.25 * 168 * 3600, rel=0.01)  # seconds out of band avoided
    assert t[0]["change"] == pytest.approx((3 * 0.75 - 3 * 0.25) * 3600, rel=0.01)
    assert goals.weigh_test([slo], t, {})["eligible"]
    assert "more of “band” than tests are allowed" in goals.weigh_test([slo], t, {2: 2000.0})["why"]
    low = [{**slo, "status": {**slo["status"], "remaining_share": 0.4}}]
    assert "less than half" in goals.weigh_test(low, t, {})["why"]
    burning = [{**slo, "status": {**slo["status"], "status": "at_risk"}}]
    assert "already at risk" in goals.weigh_test(burning, t, {})["why"]
    limit = touched("limit", id=3, name="ceiling", max=350.0)
    _, lt = goals.effects([limit], y, held, 3600, 1.0, 3, 3, NOW)
    assert "limit “ceiling” at risk" in goals.weigh_test([limit], lt, {})["why"]
    assert not goals.weigh_test([budget], [{**test[0], "change": 99.0}], {})["eligible"]

    # Harm with nothing more important served rules a remedy out; harm to an
    # objective of the same rank as the one helped is a trade for a person.
    floor = touched("limit", id=4, name="floor", min=350.0)  # the condition keeps it above the floor
    r4, _ = goals.effects([floor, slo], y, held, 3600, 1.0, 3, 3, NOW)
    verdict = goals.weigh_remedy([floor, slo], r4)
    assert not verdict["eligible"] and "against “floor”" in verdict["why"]
    other = {**slo, "id": 5, "name": "other", "max": None, "min": 350.0}
    r5, _ = goals.effects([slo, other], y, held, 3600, 1.0, 3, 3, NOW)
    assert goals.weigh_remedy([slo, other], r5)["trade"] is True


DAYS = 14
HOURS = DAYS * 24
END = T0 + timedelta(days=DAYS)


def hour(h, minutes=0):
    return T0 + timedelta(hours=int(h), minutes=minutes)


@pytest.fixture
def building(tmp_path):
    """Power use rises by 80 W whenever the attic fan runs."""
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    rng = np.random.default_rng(5)
    fan = rng.random(HOURS) < 0.2
    rows = [
        ev(hour(i), "fan.attic", state="on" if on else "off")
        for i, on in enumerate(fan)
        if i == 0 or on != fan[i - 1]
    ]
    for h in range(HOURS):
        rows += [
            ev(hour(h, m), "sensor.power", value=float(300 + 80 * fan[h] + rng.normal(0, 8)))
            for m in range(0, 60, 10)
        ]
    events.insert(rows, dedupe=False)
    beliefs = Beliefs(events, meta, BUCKET, 28)
    planner = Planner(meta, packs.load())
    planner.objectives = Objectives(meta, beliefs.ctx)
    beliefs.on_evaluated = planner.plan
    set_id = beliefs.create_set(
        {
            "title": "power",
            "effect": {"kind": "series", "series": "reading:sensor.power"},
            "since": T0,
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "hypotheses": [
                {
                    "title": "fan",
                    "condition": {"kind": "state", "entity": "fan.attic", "state": "on"},
                    "direction": "increases",
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                }
            ],
        }
    )
    yield events, meta, beliefs, planner, set_id, fan
    events.close()
    meta.close()


def recs(meta, set_id):
    return {r["kind"]: r for r in meta.list_recommendations(rival_set_id=set_id, status="open")}


ENERGY = dict(kind="budget", series="reading:sensor.power", period="week", rate=True, scale=0.001, unit="kWh")


def test_with_no_objectives_nothing_changes(building):
    events, meta, beliefs, planner, set_id, fan = building
    beliefs.evaluate(set_id, END)
    found = recs(meta, set_id)
    # No anomaly raised this and no objective is declared: a test, and no remedy.
    assert set(found) == {"test"} and found["test"]["score"] < 10 and found["test"]["effects"] is None


def test_a_budget_in_no_hurry_is_worth_a_test_first(building):
    events, meta, beliefs, planner, set_id, fan = building
    now = END + timedelta(minutes=1)  # the first minute of a new week
    planner.objectives.create(spec(name="energy", cap=500, **ENERGY), now)
    beliefs.evaluate(set_id, now)
    found = recs(meta, set_id)
    remedy, test = found["remedy"], found["test"]
    assert remedy["title"] == "Turn fan.attic off." and "saves on “energy”" in remedy["reason"]
    (effect,) = remedy["effects"]
    # Half-believed to be causal, on a fifth of the time, 80 W, for the week ahead.
    expected = -0.5 * fan.mean() * 80 * 168 * 0.001
    assert effect["change"] == pytest.approx(expected, rel=0.15) and effect["unit"] == "kWh"
    assert effect["name"] == "energy" and effect["status"] == "ok"
    assert 10 <= remedy["score"] < 11 < test["score"] < 12
    assert "worth settling before acting" in test["reason"]
    assert test["effects"][0]["change"] > 0  # the test itself spends a little energy


def test_a_budget_in_trouble_is_acted_on_at_once(building):
    events, meta, beliefs, planner, set_id, fan = building
    # Fourteen days in, at the start of a week: give the budget some history to burn.
    now = END + timedelta(days=2)
    for h in range(48):
        events.insert(
            [ev(END + timedelta(hours=h, minutes=m), "sensor.power", value=380.0) for m in range(0, 60, 10)],
            dedupe=False,
        )
    status = planner.objectives.create(spec(name="energy", cap=40, **ENERGY), now)["status"]
    assert status["status"] == "at_risk"
    beliefs.evaluate(set_id, now)
    found = recs(meta, set_id)
    assert found["remedy"]["score"] >= 20 and "which is in trouble" in found["remedy"]["reason"]
    assert found["test"]["score"] < 10  # still offered, but the fix does not wait for it


def test_an_objective_in_trouble_is_not_spent_on_tests(building):
    events, meta, beliefs, planner, set_id, fan = building
    # Power is above 350 W whenever the fan runs: a fifth of the time, against a 5% allowance.
    planner.objectives.create(
        spec(
            name="quiet load",
            kind="slo",
            series="reading:sensor.power",
            max=350,
            target=0.95,
            window_seconds=7 * 86400,
        ),
        END,
    )
    assert planner.objectives.list()[0]["status"]["status"] == "breached"
    beliefs.evaluate(set_id, END)
    found = recs(meta, set_id)
    assert "test" not in found  # testing would push a breached objective further out
    assert (
        found["remedy"]["score"] >= 30
        and found["remedy"]["effects"][0]["unit"] == "seconds outside its bounds"
    )


def test_a_limit_overrides_what_would_help_a_lesser_objective(tmp_path):
    """A heater keeps a room above its floor but makes it too warm for comfort.
    Turning it off would help comfort and breach the floor, so it is not offered."""
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    rng = np.random.default_rng(8)
    heat = rng.random(HOURS) < 0.5
    rows = [
        ev(hour(i), "switch.heater", state="on" if on else "off")
        for i, on in enumerate(heat)
        if i == 0 or on != heat[i - 1]
    ]
    for h in range(HOURS):
        rows += [
            ev(hour(h, m), "sensor.room", value=float((74 if heat[h] else 60) + rng.normal(0, 0.5)))
            for m in range(0, 60, 10)
        ]
    events.insert(rows, dedupe=False)
    beliefs = Beliefs(events, meta, BUCKET, 28)
    planner = Planner(meta, packs.load())
    planner.objectives = Objectives(meta, beliefs.ctx)
    beliefs.on_evaluated = planner.plan
    anomaly = meta.insert_anomaly(
        {
            "series": "reading:sensor.room",
            "entity": "sensor.room",
            "start_time": END.isoformat(),
            "end_time": END.isoformat(),
            "status": "open",
            "direction": "high",
            "peak_score": 9.0,
            "peak_time": END.isoformat(),
            "model": "baseline",
            "origin": "live",
        }
    )
    set_id = beliefs.create_set(
        {
            "title": "room",
            "effect": {"kind": "series", "series": "reading:sensor.room"},
            "since": T0,
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "anomaly_id": anomaly,
            "hypotheses": [
                {
                    "title": "heater",
                    "condition": {"kind": "state", "entity": "switch.heater", "state": "on"},
                    "direction": "increases",
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                }
            ],
        }
    )
    beliefs.evaluate(set_id, END)
    assert "remedy" in recs(meta, set_id)  # with no objectives, the anomaly alone suggests it

    week = 7 * 86400
    planner.objectives.create(
        spec(
            name="not too warm",
            kind="slo",
            series="reading:sensor.room",
            max=72,
            target=0.9,
            window_seconds=week,
        ),
        END,
    )
    beliefs.evaluate(set_id, END)
    assert recs(meta, set_id)["remedy"]["score"] >= 30  # comfort alone says turn it off

    planner.objectives.create(
        spec(name="floor", kind="limit", series="reading:sensor.room", min=65, importance="protect"), END
    )
    beliefs.evaluate(set_id, END)
    assert "remedy" not in recs(meta, set_id)  # the floor outranks comfort
    withdrawn = [
        r for r in meta.list_recommendations(rival_set_id=set_id, status="withdrawn") if r["kind"] == "remedy"
    ]
    assert len(withdrawn) == 1
    events.close()
    meta.close()


def test_remedy_outcome_is_measured_against_its_prediction(building):
    events, meta, beliefs, planner, set_id, fan = building
    rng = np.random.default_rng(1)

    def run(start_hour, level):
        for h in range(start_hour, start_hour + 6):
            events.insert(
                [
                    ev(
                        END + timedelta(hours=h, minutes=m),
                        "sensor.power",
                        value=float(level + rng.normal(0, 5)),
                    )
                    for m in range(0, 60, 10)
                ],
                dedupe=False,
            )

    # The fan runs for six hours, and then someone acts on the advice.
    events.insert([ev(END, "fan.attic", state="on")], dedupe=False)
    run(0, 380)
    acted = END + timedelta(hours=6)
    planner.objectives.create(spec(name="energy", cap=500, **ENERGY), acted)
    beliefs.evaluate(set_id, acted)
    remedy = recs(meta, set_id)["remedy"]
    planner.decide(remedy["id"], "accepted", None, acted)
    planner.decide(remedy["id"], "done", "switched it off", acted)
    (pending,) = meta.list_outcomes(pending=True)
    assert pending["predicted_change"] == pytest.approx(-80, abs=6)
    assert pending["baseline"] == pytest.approx(380, abs=6)
    assert planner.measure_outcomes(acted + timedelta(hours=3)) == 0  # too soon

    run(6, 300)
    assert planner.measure_outcomes(acted + timedelta(hours=6, minutes=1)) == 1
    (outcome,) = meta.list_outcomes()
    assert outcome["realized_change"] == pytest.approx(-80, abs=6) and outcome["measured_at"]
    assert meta.list_outcomes(pending=True) == []


def test_api(tmp_path):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    events = [
        {
            "time": (now - timedelta(minutes=5 * i)).isoformat(),
            "source": "t",
            "entity": "sensor.cellar",
            "value": 33.0 - (0.2 * (12 - i) if i < 12 else 0),
        }
        for i in range(60)
    ]
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        c.post("/v1/events", json={"events": events})
        made = c.post(
            "/v1/objectives",
            json={
                "name": "No freezing",
                "kind": "limit",
                "series": "reading:sensor.cellar",
                "min": 32,
                "importance": "protect",
            },
        )
        assert made.status_code == 201, made.text
        obj = made.json()
        assert obj["status"]["status"] == "breached" and obj["test_share"] == 0.1
        assert c.post("/v1/objectives", json={"name": "x", "kind": "limit"}).status_code == 422
        assert [o["id"] for o in c.get("/v1/objectives").json()] == [obj["id"]]
        assert c.get("/v1/health").json()["objectives"] == {
            "ok": 0,
            "at_risk": 0,
            "breached": 1,
            "unknown": 0,
        }

        rt = c.app.state.runtime
        row = {
            "start_time": now.isoformat(),
            "end_time": now.isoformat(),
            "status": "open",
            "direction": "low",
            "peak_score": 9.0,
            "peak_time": now.isoformat(),
            "model": "baseline",
            "origin": "live",
        }
        rt.meta.insert_anomaly({**row, "series": "reading:sensor.cellar", "entity": "sensor.cellar"})
        rt.meta.insert_anomaly({**row, "series": "reading:sensor.porch", "entity": "sensor.porch"})
        by_series = {a["series"]: a for a in c.get("/v1/anomalies").json()}
        assert by_series["reading:sensor.cellar"]["importance"] == "urgent"
        assert by_series["reading:sensor.cellar"]["objectives"] == [obj["id"]]
        assert by_series["reading:sensor.porch"]["importance"] == "informational"

        # Loosening the limit changes its standing, and so what the anomaly is worth.
        loosened = c.put(
            f"/v1/objectives/{obj['id']}",
            json={
                "name": "No freezing",
                "kind": "limit",
                "series": "reading:sensor.cellar",
                "min": 10,
            },
        )
        assert loosened.json()["status"]["status"] == "ok" and loosened.json()["min"] == 10
        cellar = next(a for a in c.get("/v1/anomalies").json() if a["series"] == "reading:sensor.cellar")
        assert cellar["importance"] == "relevant"
        assert c.get(f"/v1/objectives/{obj['id']}").json()["name"] == "No freezing"
        assert (
            c.put(
                "/v1/objectives/99", json={"name": "x", "kind": "limit", "series": "a", "min": 1}
            ).status_code
            == 404
        )
        assert c.get("/v1/outcomes").json() == []
        assert c.delete(f"/v1/objectives/{obj['id']}").status_code == 204
        assert c.delete(f"/v1/objectives/{obj['id']}").status_code == 404
        assert c.get("/v1/objectives").json() == [] and c.get("/v1/objectives/1").status_code == 404

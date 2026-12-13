from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae import packs
from horae.api import create_app
from horae.belief.likelihood import Bernoulli, Normal, Poisson
from horae.belief.service import Beliefs
from horae.decide import Planner, expected_gain
from horae.store import EventStore, MetaStore
from test_belief import ev

BUCKET = 300
T0 = datetime(2026, 11, 2, tzinfo=UTC)
DAYS = 14
HOURS = DAYS * 24
END = T0 + timedelta(days=DAYS)


def hour(h, minutes=0):
    return T0 + timedelta(hours=int(h), minutes=minutes)


def power_rows(h, level, rng):
    return [ev(hour(h, m), "sensor.power", value=float(level + rng.normal(0, 8))) for m in range(0, 60, 10)]


def flips(name, flags, start=0):
    rows = []
    for i, on in enumerate(flags):
        if i == 0 or on != flags[i - 1]:
            rows.append(ev(hour(start + i), name, state="on" if on else "off"))
    return rows


@pytest.fixture
def building(tmp_path):
    """Power use rises when the attic fan runs (a real cause) and when some
    unobserved load runs. A pump happens to run with that hidden load, so it
    looks like a cause without being one."""
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    rng = np.random.default_rng(5)
    hidden = rng.random(HOURS) < 0.2
    fan = rng.random(HOURS) < 0.15
    rows = flips("fan.attic", fan) + flips("switch.pump", hidden)
    for h in range(HOURS):
        rows += power_rows(h, 300 + 100 * hidden[h] + 80 * fan[h], rng)
        if rng.random() < 0.1:
            rows.append(ev(hour(h, 20), "ap.hall", message="client roamed", template_id=4))
    events.insert(rows, dedupe=False)
    meta.upsert_entities([{"id": "fan.attic", "name": "Attic fan"}, {"id": "switch.pump", "name": "Pump"}])
    anomaly_id = meta.insert_anomaly(
        {
            "series": "reading:sensor.power",
            "entity": "sensor.power",
            "start_time": END.isoformat(),
            "end_time": END.isoformat(),
            "status": "open",
            "direction": "high",
            "peak_score": 8.0,
            "peak_time": END.isoformat(),
            "model": "baseline",
            "origin": "live",
        }
    )
    beliefs = Beliefs(events, meta, BUCKET, 28)
    planner = Planner(meta, packs.load())
    beliefs.on_evaluated = planner.plan
    set_id = beliefs.create_set(
        {
            "title": "What moves power?",
            "effect": {"kind": "series", "series": "reading:sensor.power"},
            "since": T0,
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "anomaly_id": anomaly_id,
            "hypotheses": [
                {
                    "title": "fan",
                    "condition": {"kind": "state", "entity": "fan.attic", "state": "on"},
                    "direction": "increases",
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                },
                {
                    "title": "pump",
                    "condition": {"kind": "state", "entity": "switch.pump", "state": "on"},
                    "direction": "increases",
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                },
                {
                    "title": "roam",
                    "condition": {"kind": "event", "template_id": 4},
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                },
            ],
        }
    )
    yield events, meta, beliefs, planner, set_id, rng
    events.close()
    meta.close()


def hyp(meta, set_id, title):
    return next(h for h in meta.list_hypotheses(rival_set_id=set_id) if h["title"] == title)


def recs(meta, set_id, status="open"):
    return {(r["kind"], r["title"]): r for r in meta.list_recommendations(rival_set_id=set_id, status=status)}


def test_predictive_draws():
    rng = np.random.default_rng(0)
    for family, data in (
        (Bernoulli, (rng.random(200) < 0.3).astype(float)),
        (Poisson, rng.poisson(4, 200).astype(float)),
        (Normal, rng.normal(10, 2, 200)),
    ):
        f = family(data)
        draws = np.concatenate([f.predict(data, rng, 20) for _ in range(300)])
        assert abs(draws.mean() - data.mean()) < 0.2
        assert abs(draws.std() - data.std()) < 0.3
        assert len(f.predict(data[:0], rng, 5)) == 5  # with nothing seen, it draws from the prior


def test_expected_gain():
    rng = np.random.default_rng(1)
    on, off = rng.normal(380, 8, 40), rng.normal(300, 8, 200)
    same = rng.normal(300, 8, 40)
    # A clear effect and an open mind: a short test teaches a lot and settles it.
    gain, settles = expected_gain(on, off, "value", 0.5, 1.0, 3, 3)
    assert gain > 0.8 and settles > 0.9
    # Already sure: nothing left to learn.
    assert expected_gain(on, off, "value", 0.999999, 1.0, 3, 3)[0] < 0.01
    # More windows never teach less, and strong autocorrelation teaches less.
    assert (
        expected_gain(same, off, "value", 0.5, 1.0, 6, 6)[0]
        >= expected_gain(same, off, "value", 0.5, 1.0, 3, 3)[0] - 0.05
    )
    assert expected_gain(on, off, "value", 0.5, 0.05, 3, 3)[0] < gain
    # Undoing only (nothing held on) still teaches something.
    assert expected_gain(on, off, "value", 0.5, 1.0, 0, 3)[0] > 0.3


def test_levers_come_from_packs(tmp_path):
    levers = packs.load()
    planner = Planner(None, levers)
    assert (
        planner.lever_for({"kind": "state", "entity": "binary_sensor.back_door", "state": "on"}).id
        == "opening"
    )
    assert planner.lever_for({"kind": "state", "entity": "fan.attic", "state": "on"}).id == "switchable"
    rollback = planner.lever_for({"kind": "after", "time": "2026-11-01T00:00:00+00:00"})
    assert rollback.one_sided and rollback.pack == "reliability"
    # Nothing declares how to cause a log line, an anomaly or a sensor reading.
    assert planner.lever_for({"kind": "event", "template_id": 4}) is None
    assert planner.lever_for({"kind": "state", "entity": "sensor.outdoor", "state": "x"}) is None

    (tmp_path / "mine.json").write_text(
        '{"name": "physical", "levers": [{"id": "valve", "match": {"kind": "state", "entity": ["valve.*"]},'
        ' "how": "Turn it.", "effort": 3, "risk": "low"}]}'
    )
    replaced = packs.load(tmp_path)
    assert {lv.id for lv in replaced if lv.pack == "physical"} == {"valve"}  # same name replaces
    assert any(lv.pack == "reliability" for lv in replaced)


def test_recommends_tests_and_remedies_with_reasons(building):
    events, meta, beliefs, planner, set_id, rng = building
    beliefs.evaluate(set_id, END)
    fan, pump = hyp(meta, set_id, "fan"), hyp(meta, set_id, "pump")
    # Watching alone supports both the real cause and the fellow traveller.
    assert fan["status"] == pump["status"] == "supported"
    assert fan["basis"] == pump["basis"] == "observational"

    found = recs(meta, set_id)
    assert set(found) == {
        ("test", "Test whether Attic fan being on affects sensor.power"),
        ("remedy", "Turn Attic fan off."),
        ("test", "Test whether Pump being on affects sensor.power"),
        ("remedy", "Turn Pump off."),
    }  # and nothing for the roam hypothesis: no lever can cause a log line
    test = found[("test", "Test whether Pump being on affects sensor.power")]
    assert test["hypothesis_id"] == pump["id"] and test["lever"] == "physical/switchable"
    assert test["effort"] == 1 and test["risk"] == "low"
    assert test["posterior_at"] == pump["posterior"]
    assert test["expected_information_bits"] >= 0.05 and test["chance_decisive"] > 0.7
    assert test["plan"]["windows_held"] == 3 and "Switch it on or off." in test["plan"]["steps"]
    assert "cannot tell a cause from something that travels with one" in test["reason"]
    remedy = found[("remedy", "Turn Pump off.")]
    assert "associated, not yet shown to cause it" in remedy["reason"]
    assert remedy["score"] > test["score"]

    # Re-testing refreshes the same recommendations and makes no duplicates.
    beliefs.evaluate(set_id, END)
    assert len(meta.list_recommendations(rival_set_id=set_id, status=None)) == 4


def test_deliberate_tests_separate_cause_from_fellow_traveller(building):
    events, meta, beliefs, planner, set_id, rng = building
    beliefs.evaluate(set_id, END)
    fan, pump = hyp(meta, set_id, "fan"), hyp(meta, set_id, "pump")

    # Six hours of testing each: the switch is held on and off by hand,
    # while the hidden load carries on at random.
    pattern = [True, False, True, False, True, False]
    rows = flips("switch.pump", pattern, HOURS) + flips("fan.attic", [False] * 6, HOURS)
    rows += flips("fan.attic", pattern, HOURS + 6) + flips("switch.pump", [False] * 6, HOURS + 6)
    for i in range(12):
        hidden = rng.random() < 0.2
        fan_on = i >= 6 and pattern[i - 6]
        rows += power_rows(HOURS + i, 300 + 100 * hidden + 80 * fan_on, rng)
    events.insert(rows, dedupe=False)
    for which, base in ((pump, HOURS), (fan, HOURS + 6)):
        for i, on in enumerate(pattern):
            beliefs.add_intervention(
                {
                    "hypothesis_id": which["id"],
                    "since": hour(base + i),
                    "until": hour(base + i + 1),
                    "held": on,
                }
            )
    evidence = beliefs.evaluate(set_id, hour(HOURS + 12, 5))

    tried = evidence["interventional"]
    assert tried[str(pump["id"])]["design"] == "two_sided"
    assert tried[str(pump["id"])]["windows_held"] == 3 and tried[str(pump["id"])]["windows_not_held"] == 3
    assert tried[str(pump["id"])]["verdict"] == "refuted"
    assert tried[str(fan["id"])]["verdict"] == "supported"
    assert abs(tried[str(fan["id"])]["difference"] - 80) < 25

    fan, pump = hyp(meta, set_id, "fan"), hyp(meta, set_id, "pump")
    assert (pump["status"], pump["basis"]) == ("refuted", "interventional")
    assert (fan["status"], fan["basis"]) == ("supported", "interventional")

    # The plan follows: nothing more about the pump, no further test of the
    # fan, and the fan's remedy now rests on a deliberate test.
    found = recs(meta, set_id)
    assert set(found) == {("remedy", "Turn Attic fan off.")}
    assert "shown by a deliberate test" in found[("remedy", "Turn Attic fan off.")]["reason"]
    withdrawn = recs(meta, set_id, "withdrawn")
    assert ("test", "Test whether Pump being on affects sensor.power") in withdrawn and (
        "remedy",
        "Turn Pump off.",
    ) in withdrawn


def test_decisions_are_respected(building):
    events, meta, beliefs, planner, set_id, rng = building
    beliefs.evaluate(set_id, END)
    found = recs(meta, set_id)
    declined = found[("remedy", "Turn Pump off.")]
    taken = found[("test", "Test whether Pump being on affects sensor.power")]
    now = datetime.now(UTC)
    assert planner.decide(declined["id"], "rejected", "It has to run.", now)["outcome"] == "It has to run."
    assert planner.decide(taken["id"], "accepted", None, now)["status"] == "accepted"
    with pytest.raises(ValueError):
        planner.decide(declined["id"], "accepted", None, now)
    with pytest.raises(ValueError):
        planner.decide(
            found[("test", "Test whether Attic fan being on affects sensor.power")]["id"], "done", None, now
        )
    assert planner.decide(999, "accepted", None, now) is None

    beliefs.evaluate(set_id, END)  # a re-test must not undo either decision
    assert meta.get_recommendation(declined["id"])["status"] == "rejected"
    assert meta.get_recommendation(taken["id"])["status"] == "accepted"
    assert len(meta.list_recommendations(rival_set_id=set_id, status=None)) == 4
    assert planner.decide(taken["id"], "done", "Ran it Tuesday.", now)["status"] == "done"

    # Closing the set withdraws whatever is still open.
    meta.update_rival_set(set_id, {"status": "closed"})
    planner.plan(set_id, {})
    assert recs(meta, set_id) == {}


def test_unexplained_effect_and_rollback(tmp_path):
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    rng = np.random.default_rng(6)
    rows = []
    bad = np.repeat(rng.random(HOURS // 6) < 0.2, 6)  # whole stretches go bad, for no listed reason
    for h in range(HOURS):
        rows += [
            ev(hour(h, int(m)), message="m", template_id=9)
            for m in rng.integers(0, 60, rng.poisson(15.0 if bad[h] else 1.0))
        ]
    updated = hour(HOURS - 30)
    rows.append(ev(updated, "gateway", message="firmware 4.1", kind="change"))
    events.insert(rows, dedupe=False)
    beliefs = Beliefs(events, meta, BUCKET, 28)
    planner = Planner(meta, packs.load())
    beliefs.on_evaluated = planner.plan
    set_id = beliefs.create_set(
        {
            "title": "errors",
            "effect": {"kind": "series", "series": "template:9"},
            "since": T0,
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "hypotheses": [
                {
                    "title": "since the update",
                    "condition": {"kind": "after", "time": updated},
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                }
            ],
        }
    )
    beliefs.evaluate(set_id, END)
    found = recs(meta, set_id)
    look = found[("investigate", "Look for other causes of log lines like template 9")]
    assert "a cause that has not been proposed" in look["reason"] and look["posterior_at"] >= 0.5
    assert look["reason"].startswith("The question: errors.")
    # A change can be undone but not re-applied, so its test is one-sided.
    test = found.get(("test", "Test whether the change affects log lines like template 9"))
    if test:
        assert test["lever"] == "reliability/rollback" and test["plan"]["windows_held"] == 0
        assert test["effort"] == 4 and "Undo the change" in test["plan"]["steps"]

    update = hyp(meta, set_id, "since the update")
    beliefs.add_intervention(
        {"hypothesis_id": update["id"], "since": hour(HOURS - 6), "until": END, "held": False}
    )
    tried = beliefs.evaluate(set_id, END + timedelta(minutes=5))["interventional"][str(update["id"])]
    assert tried["design"] == "reversal" and tried["windows_not_held"] == 6 and tried["windows_held"] == 24
    with pytest.raises(KeyError):
        beliefs.add_intervention({"hypothesis_id": 999, "since": T0, "until": END, "held": True})
    events.close()
    meta.close()


def test_api_flow(tmp_path):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(days=10)
    rng = np.random.default_rng(7)
    fan = rng.random(240) < 0.2
    events = []
    for h in range(240):
        t = start + timedelta(hours=h)
        if h == 0 or fan[h] != fan[h - 1]:
            events.append(
                {
                    "time": t.isoformat(),
                    "source": "t",
                    "entity": "fan.attic",
                    "state": "on" if fan[h] else "off",
                }
            )
        for m in range(0, 60, 10):
            events.append(
                {
                    "time": (t + timedelta(minutes=m)).isoformat(),
                    "source": "t",
                    "entity": "sensor.power",
                    "value": float(300 + 150 * fan[h] + rng.normal(0, 10)),
                }
            )
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        c.post("/v1/backfill", json={"events": events})
        rs = c.post(
            "/v1/rival-sets",
            json={
                "title": "power",
                "effect": {"kind": "series", "series": "reading:sensor.power"},
                "since": start.isoformat(),
                "hypotheses": [
                    {"title": "fan", "condition": {"kind": "state", "entity": "fan.attic", "state": "on"}}
                ],
            },
        ).json()
        fan_id = rs["hypotheses"][0]["id"]

        (rec,) = c.get("/v1/recommendations").json()
        assert rec["kind"] == "test" and rec["status"] == "open" and rec["rival_set_id"] == rs["id"]
        shown = c.get(f"/v1/recommendations/{rec['id']}").json()
        assert shown["title"] == "Test whether fan.attic being on affects sensor.power"
        assert shown["reason"].startswith("The question: power. One explanation, “fan”, stands at")
        assert (
            "one-hour windows" in shown["plan"]["steps"]
            and "regard to sensor.power" in shown["plan"]["steps"]
        )
        assert c.post(f"/v1/recommendations/{rec['id']}/done").status_code == 409
        assert c.post(f"/v1/recommendations/{rec['id']}/accept").json()["status"] == "accepted"
        assert c.get("/v1/recommendations").json() == []
        assert len(c.get("/v1/recommendations", params={"status": "accepted"}).json()) == 1

        span = {
            "hypothesis_id": fan_id,
            "since": (now - timedelta(hours=3)).isoformat(),
            "until": now.isoformat(),
            "held": True,
            "recommendation_id": rec["id"],
            "note": "by hand",
        }
        made = c.post("/v1/interventions", json=span)
        assert made.status_code == 201 and made.json()["rival_set_id"] == rs["id"]
        assert len(c.get("/v1/interventions", params={"hypothesis_id": fan_id}).json()) == 1
        latest = c.get(f"/v1/rival-sets/{rs['id']}").json()["evidence"]
        assert latest["interventional"][str(fan_id)]["design"] == "reversal"
        done = c.post(f"/v1/recommendations/{rec['id']}/done", json={"note": "Ran it."}).json()
        assert done["status"] == "done" and done["outcome"] == "Ran it."

        assert c.post("/v1/interventions", json={**span, "hypothesis_id": 999}).status_code == 404
        assert c.post("/v1/interventions", json={**span, "until": span["since"]}).status_code == 422
        assert c.get("/v1/recommendations/999").status_code == 404
        assert c.post("/v1/recommendations/999/accept").status_code == 404
        levers = c.get("/v1/levers").json()
        assert {"physical", "reliability", "security"} == {lv["pack"] for lv in levers}

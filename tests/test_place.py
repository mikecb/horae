from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae import packs, place
from horae.api import create_app
from horae.place import Behaviour, Placer, decide, false_positive_bound, shape
from horae.store import EventStore, MetaStore
from horae.store.events import EventRow
from test_access import access_file

HOURS = 28 * 24
NOW = datetime(2026, 12, 1, tzinfo=UTC)


# The shape test: known answers


def sawtooth(rng, rate, lo=20.0, hi=100.0, hours=HOURS):
    """Something that runs down from ``hi`` at about ``rate`` an hour and is
    put back when it gets to about ``lo``."""
    out, v = np.empty(hours), hi
    for i in range(hours):
        v -= rate * rng.uniform(0.5, 1.5)
        if v < lo * rng.uniform(0.5, 1.25):
            v = hi
        out[i] = v
    return np.round(out, 1)


def ones_that_run_one_way(rng):
    yield "drain", sawtooth(rng, rng.uniform(0.2, 3))  # a battery, recharged
    yield "fill", 100 - sawtooth(rng, rng.uniform(0.2, 3))  # a tank or a disk, emptied
    yield "fill", np.cumsum(rng.exponential(rng.uniform(0.1, 5), HOURS))  # a meter
    uptime, v = np.empty(HOURS), 0.0
    for i in range(HOURS):
        v = 0.0 if rng.random() < 0.004 else v + 3600
        uptime[i] = v
    yield "fill", uptime  # time since a restart


def ones_that_do_not(rng):
    t = np.arange(HOURS)
    yield "a random walk", np.cumsum(rng.normal(0, 1, HOURS))
    yield "a drifting walk", np.cumsum(rng.normal(0.3, 1, HOURS))
    cycle = 20 + 5 * np.sin(2 * np.pi * t / 24 + rng.uniform(0, 6))
    yield "a daily cycle", cycle + rng.normal(0, rng.uniform(0.1, 2), HOURS)
    yield "two levels", np.where(np.cumsum(rng.random(HOURS) < 0.05) % 2 == 0, 0.0, 100.0)
    phi, x, e = rng.uniform(0.5, 0.99), np.zeros(HOURS), rng.normal(0, 1, HOURS)
    for i in range(1, HOURS):
        x[i] = phi * x[i - 1] + e[i]
    yield "an autoregression", x
    steps = np.where(rng.random(HOURS) < 0.04, rng.choice([-1, 1], HOURS), 0)
    yield "a count that steps either way", np.cumsum(steps).astype(float)
    yield "rounded noise", np.round(rng.normal(50, 3, HOURS))
    yield "bursts", np.where(rng.random(HOURS) < 0.1, rng.exponential(50, HOURS), 0.0)
    yield "a slow ramp under noise", 0.01 * t + rng.normal(0, 1, HOURS)


def test_a_drain_with_recharges_is_recovered_with_its_rate_and_resets():
    v, values = 100.0, []
    for _ in range(HOURS):
        v = 100.0 if v <= 20 else v - 0.5  # 160 hours a cycle
        values.append(v)
    found = shape(np.array(values))
    assert found["shape"] == "drain" and found["direction"] == "down"
    assert found["resets"] == 4 and found["against"] == 0 and found["share"] == 1.0
    assert found["rate_per_hour"] == pytest.approx(0.5, rel=0.02)
    assert (found["low"], found["high"]) == (20.0, 100.0)
    # Mirrored, it is a fill; gaps in the history are stepped over.
    mirrored = 100 - np.array(values)
    mirrored[100:130] = np.nan
    assert shape(mirrored)["shape"] == "fill"


def test_shapes_that_are_not_one_way_are_named():
    assert shape(np.full(HOURS, 3.0))["shape"] == "constant"
    assert shape(np.arange(10.0))["shape"] == "short"
    rare = np.zeros(HOURS)
    rare[300:] = 1
    rare[500:] = 0
    assert shape(rare)["shape"] == "holds"
    assert shape(np.sin(np.arange(HOURS) / 4))["shape"] == "varies"
    # Too few moves to say, though every one goes the same way.
    assert shape(np.repeat(np.arange(10.0), 70))["shape"] == "holds"
    # One way, but it jumps back every third step: not a drain with resets.
    assert shape(np.tile([3.0, 2.0, 1.0, 0.0], HOURS // 4))["shape"] == "varies"


def test_one_way_series_are_recovered_and_others_are_not_mistaken_for_them():
    """The known answer and the false-positive rate (CLAUDE.md): what runs one
    way is found, and of 4,500 series of nine kinds that do not, at most 1%
    may be called a drain or a fill. None is, which bounds the rate under 0.1%."""
    rng = np.random.default_rng(20261213)
    found = [(kind, shape(x)["shape"]) for _ in range(300) for kind, x in ones_that_run_one_way(rng)]
    recovered = sum(kind == got for kind, got in found) / len(found)
    assert recovered >= 0.98, recovered

    wrong: dict[str, int] = {}
    trials = 0
    for _ in range(500):
        for name, x in ones_that_do_not(rng):
            trials += 1
            if shape(x)["shape"] in ("drain", "fill"):
                wrong[name] = wrong.get(name, 0) + 1
    rate = sum(wrong.values()) / trials
    assert rate <= 0.01, wrong
    assert false_positive_bound(sum(wrong.values()), trials) <= 0.01, wrong


def test_a_noisy_drain_is_left_for_a_pack_or_a_person():
    """The test is strict on purpose: jitter as large as the step hides the
    direction, and the series is unplaced, never guessed at."""
    rng = np.random.default_rng(3)
    noisy = sawtooth(rng, 0.5) + rng.normal(0, 1.0, HOURS)
    assert shape(noisy)["shape"] == "varies"


# What a pack says, and when the history overrules it


def test_the_built_in_packs_declare_behaviours():
    declared = place.behaviours(packs.read())
    assert {b.behaviour for b in declared} <= set(place.BEHAVIOURS)

    def first(entity, unit, kind=None):
        hit = next((b for b in declared if b.fits(entity, unit, kind)), None)
        return (hit.pack, hit.id, hit.behaviour) if hit else None

    assert first("sensor.office_temperature", "°C") == ("physical", "temperature", "envelope")
    assert first("sensor.grid_import", "kWh") == ("physical", "meter", "fill")
    assert first("sensor.office_humidity", "%") == ("physical", "humidity", "envelope")
    assert first("sensor.nas_cpu_load", "%") == ("reliability", "utilisation", "envelope")
    assert first("sensor.router_uptime", "s") == ("reliability", "uptime", "fill")
    assert first("sensor.car_odometer", "mi") == ("physical", "odometer", "fill")
    assert first("sensor.car_range", "mi") == ("physical", "range", "envelope")
    assert first("sensor.tire_pressure_front_left", "psi") == ("physical", "pressure", "envelope")
    assert first("sensor.phone_battery", "%") == ("physical", "charge", "envelope")
    assert first("sensor.ap_main_wifi_health", "%") == ("reliability", "link_quality", "envelope")
    assert first("sensor.plug_signal_level", None) == ("reliability", "link_quality", "envelope")
    assert first("sensor.pool_used", "GB") == ("reliability", "storage", "envelope")
    # Every field given must hold, and nothing is said of what no pack knows.
    assert first("sensor.tasks_due", "%") is None
    assert first("sensor.share_index", "USD") is None
    assert not Behaviour("p", "x", "envelope", {}).fits("sensor.a", "W", None)
    with pytest.raises(ValueError):
        place.behaviours(
            {"p": {"name": "p", "behaviours": [{"id": "x", "behaviour": "wobble", "match": {}}]}}
        )


def test_a_pack_is_believed_unless_the_history_contradicts_it():
    meter = Behaviour("physical", "meter", "fill", {"unit": ["kWh"]})
    envelope = Behaviour("physical", "temperature", "envelope", {"unit": ["°C"]})
    rng = np.random.default_rng(5)
    filling = shape(np.cumsum(rng.exponential(1, HOURS)))
    varying = shape(np.cumsum(rng.normal(0, 1, HOURS)))
    short = shape(np.arange(5.0))

    agreed = decide("reading:m", filling, meter)
    assert (agreed["behaviour"], agreed["basis"], agreed["rule"]) == ("fill", "declared", "meter")
    assert agreed["provisional"] is False  # the pack and the history both say so
    # Too little history to disagree: the pack's word, provisionally.
    assert decide("reading:m", short, meter)["provisional"] is True
    assert decide("reading:m", short, meter)["behaviour"] == "fill"

    # A "meter" that goes up and down is not one, whatever its unit.
    refused = decide("reading:m", varying, meter)
    assert (refused["behaviour"], refused["basis"]) == ("unplaced", None)
    assert refused["shape"]["contradicts"] == "physical/meter says fill"
    # An "envelope" that only ever fills is a fill, learned from the history.
    learned = decide("reading:t", filling, envelope)
    assert (learned["behaviour"], learned["basis"], learned["pack"]) == ("fill", "learned", None)

    assert decide("reading:t", varying, envelope)["behaviour"] == "envelope"
    assert decide("reading:x", varying, None)["behaviour"] == "unplaced"
    assert decide("reading:x", filling, None)["basis"] == "learned"
    assert decide("template:7", varying, None)["rule"] == "log_count"


# Placing a site's series


def hourly(entity, values, unit=None, end=NOW):
    start = end - timedelta(hours=len(values))
    return [
        EventRow(
            time=start + timedelta(hours=i, seconds=30),
            received=start + timedelta(hours=i, seconds=30),
            source="test",
            entity=entity,
            kind="reading",
            value=float(v),
            state=None,
            unit=unit,
            message=None,
            severity=None,
            template_id=None,
            attributes={},
            backfill=False,
            resolution=None,
        )
        for i, v in enumerate(values)
    ]


def site(events):
    rng = np.random.default_rng(11)
    events.insert(
        hourly("sensor.office_temperature", 20 + rng.normal(0, 1, HOURS), "°C")
        + hourly("sensor.phone_battery", sawtooth(rng, 1.0), "%")
        + hourly("sensor.grid_import", np.cumsum(rng.exponential(1, HOURS)), "kWh")
        + hourly("sensor.share_index", 5000 + np.cumsum(rng.normal(0, 10, HOURS)), "USD")
        + hourly("sensor.library_size", np.repeat([40.0, 41.0, 40.0, 42.0], HOURS // 4)),
        dedupe=False,
    )


@pytest.fixture
def stores(tmp_path):
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    yield events, meta
    events.close()
    meta.close()


def test_every_series_of_a_site_is_placed(stores):
    events, meta = stores
    site(events)
    meta.upsert_entities(
        [
            {
                "id": "sensor.office_temperature",
                "kind": "sensor",
                "source": "test",
                "attributes": {"nomos_system": "sys_07FR"},
            }
        ]
    )
    placer = Placer(events, meta, place.behaviours(packs.read()))
    assert placer.store(placer.survey(NOW), NOW) == {"series": 5, "changed": 5}
    roles = {r["series"]: r for r in meta.list_roles()}

    office = roles["reading:sensor.office_temperature"]
    assert (office["behaviour"], office["basis"], office["pack"]) == ("envelope", "declared", "physical")
    assert (office["identified"], office["system"], office["unit"]) == (True, "sys_07FR", "°C")
    battery = roles["reading:sensor.phone_battery"]
    assert (battery["behaviour"], battery["basis"], battery["provisional"]) == ("drain", "learned", True)
    assert battery["identified"] is False and battery["shape"]["resets"] >= 5
    assert roles["reading:sensor.grid_import"]["provisional"] is False
    for nobody_knows in ("reading:sensor.share_index", "reading:sensor.library_size"):
        assert (roles[nobody_knows]["behaviour"], roles[nobody_knows]["basis"]) == ("unplaced", None)
    assert roles["reading:sensor.library_size"]["shape"]["shape"] == "holds"

    # A second pass changes nothing, and leaves the time each was placed.
    later = NOW + timedelta(minutes=5)
    assert placer.store(placer.survey(later), later)["changed"] == 0
    assert meta.get_role("reading:sensor.phone_battery")["placed_at"] == NOW.isoformat()

    # A person's word outranks the rest, and a pass does not write over it.
    said = placer.assert_role("reading:sensor.share_index", "none", "a market index", "mike")
    assert (said["behaviour"], said["basis"], said["provisional"]) == ("none", "asserted", False)
    assert placer.store(placer.survey(later), later)["series"] == 4
    assert meta.get_role("reading:sensor.share_index")["actor"] == "mike"
    with pytest.raises(ValueError):
        placer.assert_role("reading:sensor.share_index", "noise", "", "mike")
    with pytest.raises(ValueError):
        placer.assert_role("sensor.share_index", "none", "", "mike")
    # Withdrawn, it is placed afresh; only a person's word can be withdrawn.
    assert placer.withdraw("reading:sensor.share_index") is True
    assert placer.withdraw("reading:sensor.phone_battery") is False
    placer.store(placer.survey(later), later)
    assert meta.get_role("reading:sensor.share_index")["behaviour"] == "unplaced"


def anomaly(series, start=NOW - timedelta(days=1)):
    return {
        "series": series,
        "entity": series.split(":", 1)[1],
        "template_id": None,
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(minutes=30)).isoformat(),
        "status": "open",
        "direction": "high",
        "peak_score": 6.0,
        "peak_time": start.isoformat(),
        "peak_observed": 1.0,
        "peak_expected": 0.0,
        "model": "seasonal",
        "origin": "live",
    }


def test_the_summary_says_what_placing_would_hold_back(stores):
    events, meta = stores
    site(events)
    placer = Placer(events, meta, place.behaviours(packs.read()))
    placer.store(placer.survey(NOW), NOW)
    ids = [
        meta.insert_anomaly(anomaly(f"reading:sensor.{name}"))
        for name in ("office_temperature", "phone_battery", "share_index", "not_seen_yet")
    ]
    for anomaly_id in ids[1:3]:
        meta.insert_rival_set(
            {
                "title": "q",
                "effect": {"signal": "x"},
                "since": NOW.isoformat(),
                "window_seconds": 300,
                "stratify": "none",
                "anomaly_id": anomaly_id,
            }
        )
    found = placer.summary(NOW)
    assert found["mode"] == "shadow" and found["placed_at"] == NOW.isoformat()
    assert found["series"] == 5 and found["unplaced"] == 2 and found["unidentified"] == 5
    assert found["by_behaviour"] == {"drain": 1, "envelope": 1, "fill": 1, "unplaced": 2}
    assert found["by_basis"] == {"declared": 2, "learned": 1, "none": 2}
    assert found["anomalies"] == {
        "days": 28,
        "total": 4,
        "by_behaviour": {"drain": 1, "envelope": 1, "not_looked_at": 1, "unplaced": 1},
        "not_investigated_if_on": 2,
    }
    assert found["open_questions"]["total"] == 2 and found["open_questions"]["not_investigated_if_on"] == 2

    # In shadow nothing is held back. On, only an envelope is investigated
    # unasked, and a series not yet looked at is treated as before.
    assert all(placer.allows(a) for a in ("reading:sensor.phone_battery", "reading:sensor.share_index"))
    on = Placer(events, meta, [], mode="on")
    assert on.allows("reading:sensor.office_temperature") and on.allows("reading:sensor.not_seen_yet")
    assert not on.allows("reading:sensor.phone_battery") and not on.allows("reading:sensor.share_index")
    with pytest.raises(ValueError):
        Placer(events, meta, [], mode="sometimes")


# Through the API


def test_roles_are_read_by_anyone_and_set_only_by_a_person(tmp_path):
    path = access_file(
        tmp_path,
        tokens=[
            {"name": "owner", "token": "t-owner", "roles": ["read", "approve"]},
            {"name": "agent", "token": "t-agent", "roles": ["read", "propose", "execute"]},
        ],
    )
    settings = make_settings(tmp_path / "data", tokens=frozenset(), access_file=path)
    owner, agent = ({"Authorization": f"Bearer {t}"} for t in ("t-owner", "t-agent"))
    with TestClient(create_app(settings)) as c:
        rt = c.app.state.runtime
        site(rt.events)
        c.portal.call(rt.place, NOW)
        anomaly_id = rt.meta.insert_anomaly(anomaly("reading:sensor.phone_battery"))

        roles = c.get("/v1/roles", headers=agent).json()
        assert len(roles) == 5
        assert [r["series"] for r in c.get("/v1/roles?behaviour=unplaced", headers=agent).json()] == [
            "reading:sensor.library_size",
            "reading:sensor.share_index",
        ]
        assert c.get("/v1/roles?basis=learned", headers=agent).json()[0]["behaviour"] == "drain"
        assert c.get("/v1/roles/reading:sensor.nothing", headers=agent).status_code == 404
        assert c.get("/v1/placing", headers=agent).json()["by_behaviour"]["unplaced"] == 2
        # An anomaly says what its series is placed as.
        assert c.get(f"/v1/anomalies/{anomaly_id}", headers=agent).json()["behaviour"] == "drain"
        assert c.get("/v1/anomalies", headers=agent).json()[0]["behaviour"] == "drain"

        # An agent proposes and never decides what a signal is.
        say = {"behaviour": "none", "note": "a market index"}
        assert c.put("/v1/roles/reading:sensor.share_index", json=say, headers=agent).status_code == 403
        assert c.delete("/v1/roles/reading:sensor.share_index", headers=agent).status_code == 403
        said = c.put("/v1/roles/reading:sensor.share_index", json=say, headers=owner)
        assert said.status_code == 200, said.text
        assert (said.json()["basis"], said.json()["actor"]) == ("asserted", "owner")
        wrong = c.put("/v1/roles/reading:sensor.share_index", json={"behaviour": "noise"}, headers=owner)
        assert wrong.status_code == 422
        assert c.get("/v1/audit", headers=owner).json()[0]["event"] == "role.asserted"

        # Many at once, by series or entity id, with wildcards.
        many = {
            "match": ["sensor.library_*", "reading:sensor.share_index", "sensor.nothing"],
            "behaviour": "none",
        }
        assert c.post("/v1/roles", json=many, headers=agent).status_code == 403
        marked = c.post("/v1/roles", json=many, headers=owner)
        assert marked.status_code == 200, marked.text
        assert sorted(r["series"] for r in marked.json()) == [
            "reading:sensor.library_size",
            "reading:sensor.share_index",
        ]
        assert c.get("/v1/audit", headers=owner).json()[0]["detail"]["series"] == 2
        assert c.post("/v1/roles", json={**many, "match": ["sensor.nothing"]}, headers=owner).json() == []
        assert c.get("/v1/placing", headers=agent).json()["by_behaviour"]["none"] == 2

        assert c.delete("/v1/roles/reading:sensor.share_index", headers=owner).status_code == 204
        assert c.delete("/v1/roles/reading:sensor.share_index", headers=owner).status_code == 404
        assert c.get("/v1/roles/reading:sensor.share_index", headers=agent).status_code == 404


def test_placing_on_holds_back_only_what_is_not_an_envelope(tmp_path):
    with TestClient(create_app(make_settings(tmp_path, placing="on")), headers=AUTH) as c:
        rt = c.app.state.runtime
        site(rt.events)
        c.portal.call(rt.place, NOW)
        assert c.get("/v1/placing").json()["mode"] == "on"
        held = rt.meta.insert_anomaly(anomaly("reading:sensor.phone_battery"))
        kept = rt.meta.insert_anomaly(anomaly("reading:sensor.office_temperature"))
        assert not rt.placer.allows("reading:sensor.phone_battery")
        assert rt.placer.allows("reading:sensor.office_temperature")
        # Asked for by hand, either is still investigated.
        for anomaly_id in (held, kept):
            assert c.post(f"/v1/anomalies/{anomaly_id}/investigate").status_code in (200, 201, 202)

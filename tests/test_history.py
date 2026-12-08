"""Long history: hourly and daily summaries that outlive the raw events."""

from datetime import UTC, datetime, timedelta

import pytest

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.history import History
from horae.series import zone
from horae.store import EventStore
from horae.store.events import EventRow

T0 = datetime(2026, 6, 1, tzinfo=UTC)


def ev(t, entity=None, value=None, state=None, template_id=None, received=None):
    kind = "reading" if value is not None else "state" if state is not None else "log"
    return EventRow(
        time=t,
        received=received or t,
        source="test",
        entity=entity,
        kind=kind,
        value=value,
        state=state,
        unit=None,
        message="m" if kind == "log" else None,
        severity=None,
        template_id=template_id,
        attributes={},
        backfill=False,
        resolution=None,
    )


@pytest.fixture
def store(tmp_path):
    events = EventStore(tmp_path / "e.duckdb")
    yield events
    events.close()


def roll_all(h, now):
    while h.roll_up(now)["behind"]:
        pass


def test_hours_and_days_from_raw_events(store):
    # A reading every ten minutes cycling 0..5, a switch on for 90 minutes, a log line.
    rows = [ev(T0 + timedelta(minutes=10 * i), "sensor.t", value=float(i % 6)) for i in range(6 * 48)]
    rows += [
        ev(T0 + timedelta(hours=1, minutes=30), "switch.f", state="on"),
        ev(T0 + timedelta(hours=3), "switch.f", state="off"),
        ev(T0 + timedelta(hours=5, minutes=15), template_id=3),
    ]
    store.insert(rows, dedupe=False)
    h = History(store, None)
    roll_all(h, T0 + timedelta(days=2, minutes=5))

    hour = h.read("reading:sensor.t", "hourly", T0, T0 + timedelta(hours=1))
    assert len(hour) == 1
    assert hour[0]["count"] == 6 and hour[0]["mean"] == pytest.approx(2.5)
    assert (hour[0]["min"], hour[0]["max"]) == (0.0, 5.0)
    assert hour[0]["std"] == pytest.approx(1.8708, abs=1e-3)
    assert hour[0]["origin"] == "events"

    states = h.read("state:switch.f", "hourly", T0, T0 + timedelta(hours=4))
    assert [p["time"] for p in states] == [T0 + timedelta(hours=k) for k in (1, 2, 3)]
    assert states[0]["states"] == {"on": 1800}
    assert states[1]["states"] == {"on": 3600}
    assert states[2]["states"] == {"off": 3600}
    assert states[0]["changes"] == 1 and states[2]["changes"] == 1

    assert h.read("template:3", "hourly", T0, T0 + timedelta(hours=6))[0]["count"] == 1

    days = h.read("reading:sensor.t", "daily", T0, T0 + timedelta(days=2))
    assert [d["count"] for d in days] == [144, 144]
    assert days[0]["mean"] == pytest.approx(2.5)
    switch_days = h.read("state:switch.f", "daily", T0, T0 + timedelta(days=2))
    assert switch_days[0]["states"]["on"] == 5400
    # Off from 03:00 to the end of the rolled-up hours.
    assert switch_days[0]["states"]["off"] == 21 * 3600
    assert switch_days[1]["states"]["off"] == 24 * 3600


def test_late_events_move_the_cursor_back(store):
    store.insert(
        [ev(T0 + timedelta(minutes=m), "sensor.t", value=1.0) for m in range(0, 180, 10)], dedupe=False
    )
    h = History(store, None)
    roll_all(h, T0 + timedelta(hours=4))
    assert h.read("reading:sensor.t", "hourly", T0, T0 + timedelta(hours=1))[0]["mean"] == 1.0
    late = ev(T0 + timedelta(minutes=5), "sensor.t", value=7.0, received=T0 + timedelta(hours=5))
    store.insert([late], dedupe=False)
    roll_all(h, T0 + timedelta(hours=5))
    first = h.read("reading:sensor.t", "hourly", T0, T0 + timedelta(hours=1))[0]
    assert first["count"] == 7 and first["max"] == 7.0


def test_the_roll_up_works_in_chunks(store):
    store.insert([ev(T0 + timedelta(hours=k), "sensor.t", value=1.0) for k in range(100)], dedupe=False)
    h = History(store, None)
    first = h.roll_up(T0 + timedelta(hours=100), max_hours=40)
    assert first["hours"] == 40 and first["behind"] == 60
    assert h.roll_up(T0 + timedelta(hours=100), max_hours=40)["behind"] == 20
    assert h.roll_up(T0 + timedelta(hours=100), max_hours=40)["behind"] == 0
    assert len(h.read("reading:sensor.t", "hourly", T0, T0 + timedelta(hours=100))) == 100


def test_an_incomplete_hour_waits(store):
    store.insert([ev(T0 + timedelta(minutes=30), "sensor.t", value=1.0)], dedupe=False)
    h = History(store, None)
    assert h.roll_up(T0 + timedelta(minutes=40))["hours"] == 0
    assert h.read("reading:sensor.t", "hourly", T0, T0 + timedelta(hours=1)) == []
    roll_all(h, T0 + timedelta(hours=1))
    assert len(h.read("reading:sensor.t", "hourly", T0, T0 + timedelta(hours=1))) == 1


def test_retention_deletes_only_what_was_rolled_up(store):
    rows = [ev(T0 + timedelta(hours=k), "sensor.t", value=float(k)) for k in range(72)]
    rows += [
        ev(T0 + timedelta(hours=2), "switch.f", state="on"),
        ev(T0 + timedelta(hours=10), "switch.f", state="off"),
    ]
    store.insert(rows, dedupe=False)
    h = History(store, None)
    # Nothing rolled up yet: nothing may go.
    assert h.purge_raw(T0 + timedelta(days=2)) == 0
    h.roll_up(T0 + timedelta(hours=72), max_hours=24)  # the first day only
    removed = h.purge_raw(T0 + timedelta(days=2))
    # The bound is the cursor (a day in), not the cutoff, and the switch's
    # latest state before it stays.
    assert removed == 24 + 1
    left = store.conn.execute("SELECT count(*) FROM events WHERE entity = 'switch.f'").fetchone()[0]
    assert left == 1
    roll_all(h, T0 + timedelta(hours=72))
    # Summaries of the deleted hours are still there, and the switch's time
    # after the purge is still counted from its kept state.
    assert len(h.read("reading:sensor.t", "hourly", T0, T0 + timedelta(hours=72))) == 72
    day2 = h.read("state:switch.f", "daily", T0 + timedelta(days=1), T0 + timedelta(days=2))
    assert day2[0]["states"] == {"off": 86400}


def test_hours_before_the_raw_floor_are_final(store):
    store.insert([ev(T0 + timedelta(hours=k), "sensor.t", value=1.0) for k in range(48)], dedupe=False)
    h = History(store, None)
    roll_all(h, T0 + timedelta(hours=48))
    h.purge_raw(T0 + timedelta(days=1))
    assert h.status()["raw_from"] == T0 + timedelta(days=1)
    late = ev(T0 + timedelta(hours=3, minutes=30), "sensor.t", value=9.0, received=T0 + timedelta(hours=49))
    store.insert([late], dedupe=False)
    roll_all(h, T0 + timedelta(hours=49))
    hour3 = h.read("reading:sensor.t", "hourly", T0 + timedelta(hours=3), T0 + timedelta(hours=4))
    assert hour3[0]["count"] == 1 and hour3[0]["max"] == 1.0
    # The late event can never be rolled up, so it goes at the next purge.
    h.purge_raw(T0 + timedelta(days=1))
    assert store.conn.execute("SELECT count(*) FROM events WHERE value = 9.0").fetchone()[0] == 0


def test_tiers_are_kept_for_their_own_time(store):
    store.insert([ev(T0 + timedelta(hours=k), "sensor.t", value=1.0) for k in range(24 * 10)], dedupe=False)
    h = History(store, None, keep_hourly_days=3, keep_daily_days=7)
    now = T0 + timedelta(days=10)
    roll_all(h, now)
    dropped = h.purge_tiers(now)
    assert dropped == {"hourly": 24 * 7, "daily": 3}
    assert h.status()["hourly"]["from"] == T0 + timedelta(days=7)
    assert h.status()["daily"]["from"] == T0 + timedelta(days=3)


def test_days_are_local_and_follow_daylight_saving(store):
    # New York: the spring change on 8 March 2026 makes a 23-hour day.
    start = datetime(2026, 3, 7, 5, tzinfo=UTC)  # midnight in New York
    store.insert([ev(start + timedelta(hours=k), "sensor.t", value=1.0) for k in range(72)], dedupe=False)
    h = History(store, zone("America/New_York"))
    roll_all(h, start + timedelta(hours=72))
    days = h.read("reading:sensor.t", "daily", start, start + timedelta(hours=71))
    assert [d["count"] for d in days] == [24, 23, 24]
    assert [d["time"] for d in days] == [
        start,
        start + timedelta(hours=24),
        start + timedelta(hours=47),
    ]


def test_summaries_fill_gaps_and_raw_events_win(store):
    h = History(store, None)
    now = T0 + timedelta(days=3)
    summaries = [
        {"series": "reading:sensor.t", "start": T0 + timedelta(hours=k), "mean": 5.0, "min": 4.0, "max": 6.0}
        for k in range(48)
    ]
    assert h.add_summaries(summaries, now) == {"stored": 48, "skipped": 0}
    assert h.add_summaries(summaries[:5], now) == {"stored": 5, "skipped": 0}  # repeated, replaced
    day = h.read("reading:sensor.t", "daily", T0, T0 + timedelta(days=1))[0]
    assert day["count"] == 24 and day["mean"] == 5.0 and day["origin"] == "summary"

    store.insert([ev(T0 + timedelta(minutes=m), "sensor.t", value=1.0) for m in (5, 15)], dedupe=False)
    roll_all(h, now)
    first = h.read("reading:sensor.t", "hourly", T0, T0 + timedelta(hours=2))
    assert (first[0]["count"], first[0]["mean"], first[0]["origin"]) == (2, 1.0, "events")
    assert first[1]["origin"] == "summary"
    day = h.read("reading:sensor.t", "daily", T0, T0 + timedelta(days=1))[0]
    assert day["count"] == 25 and day["origin"] == "summary"

    # Where raw events have been rolled up, a summary is skipped.
    assert h.add_summaries(summaries[:1], now) == {"stored": 0, "skipped": 1}
    # So are hours not yet complete, and hours older than the hourly tier keeps.
    late = {"series": "reading:sensor.t", "start": now, "mean": 1.0}
    old = {"series": "reading:sensor.t", "start": now - timedelta(days=4000), "mean": 1.0}
    assert h.add_summaries([late, old], now) == {"stored": 0, "skipped": 2}


def test_routes(tmp_path):
    from fastapi.testclient import TestClient

    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        body = {
            "summaries": [
                {
                    "series": "reading:sensor.t",
                    "start": (hour + timedelta(hours=k)).isoformat(),
                    "mean": 20.0 + k,
                }
                for k in range(2)
            ]
        }
        assert c.post("/v1/summaries", json=body).json() == {"stored": 2, "skipped": 0}
        bad = {
            "summaries": [
                {"series": "reading:sensor.t", "start": hour.replace(minute=5).isoformat(), "mean": 1}
            ]
        }
        assert c.post("/v1/summaries", json=bad).status_code == 422
        flipped = {
            "summaries": [{"series": "reading:x", "start": hour.isoformat(), "mean": 1, "min": 2, "max": 0}]
        }
        assert c.post("/v1/summaries", json=flipped).status_code == 422
        assert (
            c.post(
                "/v1/summaries", json={"summaries": [{**body["summaries"][0], "series": "state:x"}]}
            ).status_code
            == 422
        )

        r = c.get("/v1/series/reading:sensor.t", params={"resolution": "hourly"})
        assert r.status_code == 200
        points = r.json()["points"]
        assert r.json()["bucket_seconds"] == 3600
        assert [p["value"] for p in points] == [20.0, 21.0]
        assert points[0]["origin"] == "summary"
        assert c.get("/v1/series/reading:none", params={"resolution": "daily"}).status_code == 404
        assert c.get("/v1/series/reading:sensor.t", params={"resolution": "weekly"}).status_code == 422
        assert c.get("/v1/health").json()["history"]["hourly"]["rows"] == 2


def test_the_runtime_rolls_up_and_applies_retention(tmp_path):
    from fastapi.testclient import TestClient

    now = datetime.now(UTC)
    old = now - timedelta(days=3)
    events = [
        {"time": (t).isoformat(), "source": "test", "entity": "sensor.t", "value": 2.0}
        for t in (old, old + timedelta(minutes=1), now - timedelta(hours=2))
    ]
    with TestClient(create_app(make_settings(tmp_path, retention_days=1)), headers=AUTH) as c:
        assert c.post("/v1/events", json={"events": events}).json()["stored"] == 3
        (rt,) = c.app.state.sites.values()
        done = c.portal.call(rt.keep_history)
        assert done["rolled_up"]["hours"] > 48
        assert done["dropped"]["raw"] == 2  # the two old readings, now rolled up
        r = c.get(
            "/v1/series/reading:sensor.t",
            params={"resolution": "daily", "since": (old - timedelta(days=1)).isoformat()},
        )
        assert sum(p["count"] for p in r.json()["points"]) == 3

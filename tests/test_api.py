import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app


def reading(minute, value, entity="sensor.living_room_temperature"):
    return {
        "time": f"2026-11-29T14:{minute:02d}:00Z",
        "source": "home_assistant",
        "entity": entity,
        "value": value,
        "unit": "°C",
        "attributes": {"device_class": "temperature"},
    }


def test_requires_token(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as c:
        assert c.get("/v1/health").status_code == 401
        assert c.get("/v1/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert c.get("/v1/health", headers=AUTH).status_code == 200
        assert c.get("/healthz").status_code == 200


def test_no_tokens_refuses_everything(tmp_path):
    with TestClient(create_app(make_settings(tmp_path, tokens=frozenset()))) as c:
        assert c.get("/v1/health").status_code == 401
        assert c.get("/v1/health", headers={"Authorization": "Bearer "}).status_code == 401


def test_ingest_and_query(client):
    r = client.post("/v1/events", json={"events": [reading(1, 21.4), reading(2, 21.6)]})
    assert r.json() == {"accepted": 2, "stored": 2, "duplicates": 0}

    events = client.get("/v1/events").json()["events"]
    assert [e["value"] for e in events] == [21.6, 21.4]  # newest first
    e = events[0]
    assert e["kind"] == "reading"
    assert e["time"] == "2026-11-29T14:02:00Z"
    assert e["unit"] == "°C"
    assert e["attributes"] == {"device_class": "temperature"}
    assert e["backfill"] is False


def test_query_filters(client):
    client.post(
        "/v1/events",
        json={
            "events": [
                reading(1, 20.0),
                reading(2, 21.0),
                reading(3, 45.0, entity="sensor.humidity"),
                {
                    "time": "2026-11-29T14:04:00Z",
                    "source": "home_assistant",
                    "entity": "climate.main",
                    "state": "heating",
                },
            ]
        },
    )
    get = lambda **p: client.get("/v1/events", params=p).json()["events"]
    assert len(get(entity="sensor.humidity")) == 1
    assert [e["state"] for e in get(kind="state")] == ["heating"]
    assert len(get(since="2026-11-29T14:02:00Z")) == 3
    assert len(get(until="2026-11-29T14:02:00Z")) == 1
    assert len(get(limit=2)) == 2


def test_kind_is_inferred(client):
    base = {"time": "2026-11-29T14:00:00Z", "source": "s"}
    client.post(
        "/v1/events",
        json={
            "events": [
                {**base, "value": 1},
                {**base, "state": "on"},
                {**base, "message": "it broke"},
                {**base, "kind": "change", "message": "core updated to 2026.12"},
            ]
        },
    )
    kinds = sorted(e["kind"] for e in client.get("/v1/events").json()["events"])
    assert kinds == ["change", "log", "reading", "state"]


def test_empty_event_is_rejected(client):
    r = client.post("/v1/events", json={"events": [{"time": "2026-11-29T14:00:00Z", "source": "s"}]})
    assert r.status_code == 422


def test_timezones_are_normalized(client):
    client.post(
        "/v1/events",
        json={"events": [{"time": "2026-11-29T09:00:00-05:00", "source": "s", "value": 1}]},
    )
    assert client.get("/v1/events").json()["events"][0]["time"] == "2026-11-29T14:00:00Z"


def test_retried_upload_is_deduplicated(client):
    batch = {"events": [reading(1, 21.4), reading(2, 21.6)]}
    client.post("/v1/events", json=batch)
    again = {"events": batch["events"] + [reading(3, 21.8), reading(3, 21.8)]}
    assert client.post("/v1/events", json=again).json() == {
        "accepted": 4,
        "stored": 1,
        "duplicates": 3,
    }
    assert len(client.get("/v1/events").json()["events"]) == 3


def test_backfill_is_marked_and_resumable(client):
    batch = {"resolution": "statistics", "events": [reading(1, 21.4), reading(2, 21.6)]}
    assert client.post("/v1/backfill", json=batch).json()["stored"] == 2
    assert client.post("/v1/backfill", json=batch).json()["stored"] == 0

    events = client.get("/v1/events", params={"backfill": True}).json()["events"]
    assert len(events) == 2
    assert {e["resolution"] for e in events} == {"statistics"}
    # Back-filled history does not count as live ingest.
    assert client.get("/v1/health").json()["events"]["last_received"] is None


def test_log_templates_are_mined(client):
    logs = [
        {
            "time": f"2026-11-29T14:00:{i:02d}Z",
            "source": "home_assistant",
            "kind": "log",
            "message": f"Setup of integration unifi took {i + 3}.5 seconds",
        }
        for i in range(5)
    ] + [
        {
            "time": "2026-11-29T14:01:00Z",
            "source": "home_assistant",
            "kind": "log",
            "message": "Connection to 192.168.1.20 lost",
        },
        {
            "time": "2026-11-29T14:01:01Z",
            "source": "home_assistant",
            "kind": "log",
            "message": "Connection to 192.168.1.31 lost",
        },
    ]
    client.post("/v1/events", json={"events": logs})

    templates = client.get("/v1/templates").json()
    by_text = {t["template"]: t for t in templates}
    assert by_text["Setup of integration unifi took <NUM> seconds"]["count"] == 5
    assert by_text["Connection to <IP> lost"]["count"] == 2

    tid = by_text["Connection to <IP> lost"]["id"]
    matched = client.get("/v1/events", params={"template_id": tid}).json()["events"]
    assert {e["message"] for e in matched} == {
        "Connection to 192.168.1.20 lost",
        "Connection to 192.168.1.31 lost",
    }


def test_templates_survive_restart(tmp_path):
    log = lambda s, ip: {
        "events": [
            {
                "time": f"2026-11-29T14:00:{s:02d}Z",
                "source": "s",
                "message": f"Connection to 10.0.0.{ip} lost",
            }
        ]
    }
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings), headers=AUTH) as c:
        c.post("/v1/events", json=log(1, 1))
        first = c.get("/v1/templates").json()
    with TestClient(create_app(settings), headers=AUTH) as c:
        c.post("/v1/events", json=log(2, 2))
        second = c.get("/v1/templates").json()
        assert len(c.get("/v1/events").json()["events"]) == 2
    assert len(first) == len(second) == 1
    assert second[0]["id"] == first[0]["id"]
    assert second[0]["count"] == 2


def test_entities_and_relations(client):
    entities = [
        {
            "id": "climate.main",
            "kind": "HVAC_Equipment",
            "name": "Main unit",
            "source": "home_assistant",
            "attributes": {"mac": "aa:bb:cc:dd:ee:ff"},
        },
        {"id": "room.living", "kind": "Room"},
    ]
    assert client.post("/v1/entities", json={"entities": entities}).json() == {"count": 2}
    assert client.post(
        "/v1/relations",
        json={"relations": [{"subject": "climate.main", "predicate": "serves", "object": "room.living"}]},
    ).json() == {"count": 1}

    assert client.get("/v1/entities/climate.main").json()["attributes"]["mac"] == "aa:bb:cc:dd:ee:ff"
    assert [e["id"] for e in client.get("/v1/entities", params={"kind": "Room"}).json()] == ["room.living"]
    assert len(client.get("/v1/relations", params={"entity": "room.living"}).json()) == 1

    # Re-declaring replaces.
    client.post(
        "/v1/entities", json={"entities": [{"id": "room.living", "kind": "Room", "name": "Living room"}]}
    )
    assert client.get("/v1/entities/room.living").json()["name"] == "Living room"

    # Deleting an entity removes its relations.
    assert client.delete("/v1/entities/room.living").status_code == 204
    assert client.get("/v1/entities/room.living").status_code == 404
    assert client.get("/v1/relations").json() == []
    assert client.delete("/v1/entities/room.living").status_code == 404


def test_delete_relation(client):
    rel = {"subject": "a", "predicate": "feeds", "object": "b"}
    client.post("/v1/relations", json={"relations": [rel]})
    assert client.delete("/v1/relations", params=rel).status_code == 204
    assert client.delete("/v1/relations", params=rel).status_code == 404


def test_unseen_entities_get_placeholders(client):
    client.post("/v1/entities", json={"entities": [{"id": "sensor.known", "kind": "Sensor"}]})
    client.post(
        "/v1/events",
        json={"events": [reading(1, 1.0, entity="sensor.known"), reading(1, 2.0, entity="sensor.new")]},
    )
    assert client.get("/v1/entities/sensor.known").json()["kind"] == "Sensor"
    new = client.get("/v1/entities/sensor.new").json()
    assert new["kind"] == "unknown"
    assert new["source"] == "home_assistant"


def test_health(client):
    client.post("/v1/events", json={"events": [reading(1, 21.4)]})
    h = client.get("/v1/health").json()
    assert h["status"] == "ok"
    assert h["events"]["count"] == 1
    assert h["events"]["seconds_since_last"] < 60
    assert h["entities"] == 1
    assert h["syslog"]["enabled"] is False


def test_openapi_is_served(client):
    paths = client.get("/v1/openapi.json").json()["paths"]
    assert {"/v1/events", "/v1/backfill", "/v1/entities", "/v1/relations", "/v1/health"} <= set(paths)


def test_a_body_too_large_is_refused_as_it_arrives(tmp_path):
    settings = make_settings(tmp_path, max_body_bytes=4096)
    with TestClient(create_app(settings), headers=AUTH) as c:
        small = {"events": [{"time": "2026-11-29T14:00:00Z", "source": "t", "entity": "e", "value": 1.0}]}
        assert c.post("/v1/events", json=small).status_code == 200
        big = {"events": small["events"] * 200}
        refused = c.post("/v1/events", json=big)
        assert refused.status_code == 413 and "4096 bytes" in refused.json()["detail"]

        # A body that says nothing of its length, or understates it, is still counted.
        def chunks():
            for _ in range(10):
                yield b"x" * 1000

        assert (
            c.post("/v1/events", content=chunks(), headers={"content-type": "application/json"}).status_code
            == 413
        )
        assert c.get("/v1/health").status_code == 200  # everything else carries on


def test_reads_do_not_wait_for_a_write(tmp_path):
    """A long write must not stall reads: they use their own connections, and
    read routes run off the event loop."""
    import threading
    import time

    from horae.store import MetaStore

    meta = MetaStore(tmp_path / "m.sqlite")
    meta.insert_rival_set(
        {
            "title": "q",
            "effect": {"kind": "series", "series": "reading:x"},
            "since": "2026-12-01T00:00:00+00:00",
            "stratify": "time_of_day",
            "window_seconds": 3600,
        }
    )
    with meta._lock:  # a write in progress on another thread holds this
        done = []
        reader = threading.Thread(target=lambda: done.append(meta.list_rival_sets()))
        reader.start()
        reader.join(timeout=2)
        assert done and done[0][0]["title"] == "q"
    meta.close()

    with TestClient(create_app(make_settings(tmp_path / "api")), headers=AUTH) as c:
        rt = c.app.state.runtime
        with rt.meta._lock:
            started = time.monotonic()
            for route in (
                "/v1/recommendations",
                "/v1/anomalies",
                "/v1/objectives",
                "/v1/health",
                "/v1/decider",
            ):
                assert c.get(route).status_code == 200, route
            assert time.monotonic() - started < 5


def test_only_the_newest_answer_is_read_for_each_question(tmp_path):
    from horae.store import MetaStore

    meta = MetaStore(tmp_path / "m.sqlite")
    base = {
        "kind": "next_step",
        "fingerprint": "f",
        "context": {"large": "x" * 1000},
        "choices": {"r1": "", "wait": ""},
        "mode": "advise",
        "state": "open",
        "created": "2026-12-01T00:00:00+00:00",
    }
    meta.insert_decision({**base, "rival_set_id": 1, "probabilities": {"r1": 0.2, "wait": 0.8}})
    newest = meta.insert_decision({**base, "rival_set_id": 1, "probabilities": {"r1": 0.9, "wait": 0.1}})
    meta.insert_decision({**base, "rival_set_id": 1, "probabilities": None, "error": "failed"})  # no answer
    meta.insert_decision({**base, "rival_set_id": 2, "probabilities": {"r5": 1.0, "wait": 0.0}})
    found = meta.latest_decisions([1, 2, 3])
    assert set(found) == {1, 2} and found[1]["id"] == newest and found[1]["probabilities"]["r1"] == 0.9
    assert "context" not in found[1] and meta.latest_decisions([]) == {}
    assert "context" not in meta.list_decisions(brief=True)[0] and "context" in meta.list_decisions()[0]
    meta.close()


def test_the_duckdb_memory_limit_is_checked(tmp_path):
    from horae.store import EventStore

    for good in ("512MB", "2GB", "1.5GiB", " 256mb "):
        EventStore(tmp_path / f"{good.strip()}.duckdb", memory_limit=good).close()
    for bad in ("lots", "512", "1GB'; DROP TABLE events; --", ""):
        with pytest.raises(ValueError, match="memory limit"):
            EventStore(tmp_path / "bad.duckdb", memory_limit=bad)


def test_when_an_entity_first_reported_a_state(tmp_path):
    from datetime import UTC, datetime

    from horae.store import EventStore
    from test_belief import ev

    events = EventStore(tmp_path / "e.duckdb")
    assert events.first_state_time("switch.heater") is None
    at = lambda h: datetime(2026, 12, 1, h, tzinfo=UTC)  # noqa: E731
    rows = [ev(at(h), "switch.heater", state=s) for h, s in ((9, "on"), (5, "off"), (12, "off"))]
    rows.append(ev(at(1), "sensor.x", value=1.0))
    events.insert(rows, dedupe=False)
    assert events.first_state_time("switch.heater") == at(5)
    assert events.first_state_time("sensor.x") is None  # readings are not states
    events.close()


def test_events_are_not_held_up_by_the_hourly_re_test(tmp_path):
    """Re-testing every open question took one turn of the write thread, and
    for minutes no event got in. Now each question is a turn of its own."""
    import asyncio
    import time

    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        rt = c.app.state.runtime
        tested: list[int] = []

        def slow(set_id):
            time.sleep(0.2)
            tested.append(set_id)
            if set_id == 3:
                raise ValueError("nothing to test yet")  # one set failing stops nothing

        rt.beliefs.open_sets = lambda: [1, 2, 3, 4, 5, 6]
        rt.beliefs.evaluate = slow
        before = {}

        async def event():
            await asyncio.sleep(0.05)  # arrives while the first set is being tested
            await rt.write(lambda: before.update(tested=len(tested)))

        async def both():
            done, _ = await asyncio.gather(rt.retest(), event())
            return done

        assert c.portal.call(both) == 5
        assert tested == [1, 2, 3, 4, 5, 6]
        # The event waited for the set in hand, not for all six.
        assert before["tested"] == 1

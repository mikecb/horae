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

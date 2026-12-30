import math
from collections import Counter
from datetime import UTC, datetime, timedelta

import numpy as np
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.group import ALPHA, SITE, Structure, find_groups, poisson_tail

T0 = datetime(2026, 11, 1, tzinfo=UTC)
DAYS = 28


def estate():
    """Sixty devices of five sensors each, in twelve rooms, collected by six
    integrations, all sent by one connector."""
    entities, relations = [], []
    for d in range(60):
        device = f"device.d{d}"
        entities.append({"id": device, "kind": "device", "source": "ha"})
        relations.append({"subject": device, "predicate": "located_in", "object": f"area.a{d % 12}"})
        for k in range(5):
            sensor = f"sensor.d{d}_{k}"
            entities.append({"id": sensor, "kind": "sensor", "source": "ha"})
            relations.append({"subject": sensor, "predicate": "part_of", "object": device})
            relations.append(
                {"subject": sensor, "predicate": "provided_by", "object": f"integration.i{d % 6}"}
            )
    return entities, relations


ENTITIES, RELATIONS = estate()
STRUCTURE = Structure.build(ENTITIES, RELATIONS)
SERIES = [f"reading:{e['id']}" for e in ENTITIES if e["kind"] == "sensor"]


def background(rng):
    """Every series opening anomalies by itself: one in five days as a rule,
    two a day for one series in twenty."""
    out = []
    for i, series in enumerate(SERIES):
        for _ in range(rng.poisson((2.0 if i % 20 == 0 else 0.2) * DAYS)):
            at = T0 + timedelta(seconds=float(rng.uniform(0, DAYS * 86400)))
            out.append({"id": len(out), "series": series, "start_time": at.isoformat()})
    return out


def groups_in(anomalies):
    return find_groups(
        anomalies, STRUCTURE, SERIES, since=T0, until=T0 + timedelta(days=DAYS), history_since=T0
    )


def test_poisson_tail():
    assert poisson_tail(0, 3.0) == 1.0 and poisson_tail(2, 0.0) == 0.0
    assert math.isclose(poisson_tail(1, 2.0), 1 - math.exp(-2.0))
    assert math.isclose(poisson_tail(3, 0.5), 1 - math.exp(-0.5) * (1 + 0.5 + 0.125))
    assert 0 < poisson_tail(60, 2.0) < 1e-60  # a tail far too small to reach by subtraction
    assert math.isclose(poisson_tail(5, 400.0), 1.0)


def test_structure_follows_relations_by_what_they_mean():
    entities = [{"id": i, "source": "s"} for i in ("pump", "panel", "room", "tank", "twin")]
    entities.append({"id": "meter", "source": "other"})
    relations = [
        {"subject": "pump", "predicate": "part_of", "object": "panel"},
        {"subject": "panel", "predicate": "located_in", "object": "room"},
        {"subject": "pump", "predicate": "feeds", "object": "tank"},  # the tank rests on the pump
        {"subject": "pump", "predicate": "same_as", "object": "twin"},  # says nothing of dependence
        {"subject": "room", "predicate": "contains", "object": "pump"},  # a loop does no harm
    ]
    structure = Structure.build(entities, relations)
    assert structure.over("reading:pump") == {"panel", "room", "source:s", SITE}
    assert structure.over("reading:tank") == {"pump", "panel", "room", "source:s", SITE}
    assert structure.over("reading:twin") == {"source:s", SITE}
    assert structure.over("template:7") == {SITE} and structure.unread == 1


def test_bursts_are_found_on_the_part_that_accounts_for_them():
    """Known answer: a burst is planted under a device, a room, an integration
    and the whole site, on top of every series opening anomalies by itself.
    Measured over 50 trials of each: 196 of 200 found whole, as one group, on
    the part they were planted under. Here, 12 of each, all found."""
    planted = {"device.d7": 5, "area.a3": 12, "integration.i2": 20, SITE: 60}
    right = Counter()
    for seed in range(12):
        rng = np.random.default_rng(100 + seed)
        for part, size in planted.items():
            anomalies = background(rng)
            at = T0 + timedelta(days=20, hours=float(rng.uniform(0, 24)))
            under = [s for s in SERIES if part in STRUCTURE.over(s)]
            for j, series in enumerate(rng.choice(under, size, replace=False)):
                start = at + timedelta(seconds=float(rng.uniform(0, 900)))
                anomalies.append({"id": 10**6 + j, "series": str(series), "start_time": start.isoformat()})
            found = [g for g in groups_in(anomalies) if any(a["id"] >= 10**6 for a in g["anomalies"])]
            whole = len(found) == 1 and sum(a["id"] >= 10**6 for a in found[0]["anomalies"]) >= 0.9 * size
            right[part] += whole and found[0]["part"] == part and found[0]["chance"] < ALPHA
    assert right == dict.fromkeys(planted, 12)


def test_series_acting_alone_are_seldom_grouped():
    """False-positive rate: 300 series opening anomalies independently, about
    100 a day between them. Measured: 1 group in 560 days. Here, at most one
    in 168."""
    found = sum(len(groups_in(background(np.random.default_rng(seed)))) for seed in range(6))
    assert found <= 1


def test_a_busy_hour_is_judged_as_a_busy_hour():
    """Anomalies keep the hours people do. Forty series that turn anomalous at
    seven every morning are no burst on the twenty-eighth morning; the same
    forty at three in the night are."""
    rng = np.random.default_rng(5)
    early = [s for s in SERIES if "_0" in s][:40]

    def at(day, hour, series, n):
        start = T0 + timedelta(days=day, hours=hour, seconds=float(rng.uniform(0, 600)))
        return {"id": n, "series": series, "start_time": start.isoformat()}

    mornings = [at(day, 7, s, 0) for day in range(DAYS) for s in early]
    last_day = dict(since=T0 + timedelta(days=DAYS - 1), until=T0 + timedelta(days=DAYS), history_since=T0)
    assert find_groups(mornings, STRUCTURE, SERIES, **last_day) == []
    night = mornings + [at(DAYS - 1, 3, s, 1) for s in early]
    (group,) = find_groups(night, STRUCTURE, SERIES, **last_day)
    assert group["series"] == 40 and datetime.fromisoformat(group["start_time"]).hour == 3


def test_groups_are_reported_and_nothing_is_opened(tmp_path):
    now = datetime.now(UTC).replace(microsecond=0)
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        rt = c.app.state.runtime
        sensors = [f"sensor.s{i}" for i in range(8)]
        c.post(
            "/v1/entities",
            json={
                "entities": [{"id": "device.ups", "kind": "host", "name": "The UPS", "source": "test"}]
                + [{"id": s, "kind": "sensor", "source": "test"} for s in sensors]
            },
        )
        c.post(
            "/v1/relations",
            json={
                "relations": [
                    {"subject": s, "predicate": "depends_on", "object": "device.ups"} for s in sensors[:5]
                ]
            },
        )

        def anomaly(entity, minutes_ago):
            start = now - timedelta(minutes=minutes_ago)
            return rt.meta.insert_anomaly(
                {
                    "series": f"reading:{entity}",
                    "entity": entity,
                    "template_id": None,
                    "start_time": start.isoformat(),
                    "end_time": (start + timedelta(minutes=15)).isoformat(),
                    "status": "closed",
                    "direction": "high",
                    "peak_score": 6.0,
                    "peak_time": start.isoformat(),
                    "peak_observed": 1.0,
                    "peak_expected": 0.0,
                    "model": "baseline",
                    "origin": "live",
                }
            )

        ids = [anomaly(s, 120 + i) for i, s in enumerate(sensors[:5])]
        anomaly(sensors[6], 600)  # by itself, hours earlier
        anomaly(sensors[7], 20 * 1440)  # the record goes back twenty days
        report = c.get("/v1/groups").json()
        assert report["anomalies"] == 6 and report["grouped"] == 5 and report["questions_if_grouped"] == 2
        (group,) = report["groups"]
        assert group["part"] == "device.ups" and group["part_kind"] == "host"
        assert group["part_name"] == "The UPS" and group["series"] == group["series_under_part"] == 5
        assert sorted(a["id"] for a in group["anomalies"]) == sorted(ids)
        assert group["others_at_the_time"] == 0 and group["chance"] < ALPHA < group["expected"]
        # A range with none of them in it.
        earlier = (now - timedelta(days=3)).isoformat().replace("+00:00", "Z")
        day_before = (now - timedelta(days=2)).isoformat().replace("+00:00", "Z")
        assert c.get(f"/v1/groups?since={earlier}&until={day_before}").json()["groups"] == []
        assert c.get(f"/v1/groups?since={day_before}&until={earlier}").status_code == 422
        # It reports only: no question was opened.
        assert c.get("/v1/rival-sets").json() == []


def test_a_connector_that_sends_nearly_everything_is_the_site():
    """One connector sends every reading and another only declares structure.
    A burst across the first is the site's, and is not named for the connector."""
    entities = ENTITIES + [{"id": "nomos:switch", "kind": "host", "source": "nomos"}]
    structure = Structure.build(entities, RELATIONS)
    assert "source:ha" in structure.over(SERIES[0])
    rng = np.random.default_rng(9)
    anomalies = background(rng)
    at = T0 + timedelta(days=20, hours=3)
    for j, series in enumerate(rng.choice(SERIES, 60, replace=False)):
        start = at + timedelta(seconds=float(rng.uniform(0, 900)))
        anomalies.append({"id": 10**6 + j, "series": str(series), "start_time": start.isoformat()})
    found = find_groups(
        anomalies, structure, SERIES, since=T0, until=T0 + timedelta(days=DAYS), history_since=T0
    )
    (group,) = [g for g in found if any(a["id"] >= 10**6 for a in g["anomalies"])]
    assert group["part"] == SITE

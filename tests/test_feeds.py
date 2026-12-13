"""The feeds Horae publishes for the platform's other systems (docs/feeds.md)."""

import json
import time
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae import feeds, oidc
from horae.access import Access, AccessError
from horae.api import create_app
from horae.objectives import ObjectiveIn
from horae.store import MetaStore

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
ISSUER = "https://id.example.test"


class Standing:
    """Objectives as the publisher sees them: only their statuses."""

    def __init__(self):
        self.statuses = {}


def objective(meta, name="power", kind="slo"):
    fields = {"name": name, "kind": kind, "series": "reading:sensor.x"}
    fields |= {"target": 0.99, "window_seconds": 86400, "max": 10} if kind == "slo" else {"max": 10}
    return meta.insert_objective(ObjectiveIn(**fields).model_dump(mode="json"))


def anomaly(meta, start, status="open"):
    return meta.insert_anomaly(
        {
            "series": "reading:sensor.x",
            "entity": "sensor.x",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(minutes=15)).isoformat(),
            "status": status,
            "direction": "high",
            "peak_score": 5.0,
            "peak_time": start.isoformat(),
            "model": "baseline",
            "origin": "live",
        }
    )


@pytest.fixture
def meta(tmp_path):
    store = MetaStore(tmp_path / "m.sqlite")
    yield store
    store.close()


def values(lines):
    return {x["key"]["indicator"]: x["record"]["value"] for x in lines if not x.get("trailer")}


def test_readings_are_published_when_they_change(meta):
    standing = Standing()
    pub = feeds.Publisher(meta, standing, "main", detecting=True)
    slo = objective(meta)
    standing.statuses[slo] = {"status": "at_risk", "remaining_share": 0.25}

    assert pub.publish(NOW) == 4
    first = feeds.snapshot(meta, "readings")
    trailer = {"feed": "readings", "v": 1, "trailer": True, "cursor": "4", "count": 4}
    assert first[-1] == trailer | {"more": False}
    assert values(first) == {
        "horae:main:anomalies.open": 0,
        "horae:main:anomalies.opened_24h": 0,
        f"horae:main:objective.{slo}.standing": 1,
        f"horae:main:objective.{slo}.remaining_share": 0.25,
    }
    line = first[0]
    assert set(line) == {"feed", "v", "cursor", "op", "recorded_at", "effective_at", "key", "record"}
    # Every field is present on every line, absent or not.
    assert set(line["record"]) == {"indicator", "name", "value", "unit", "at", "ref", "site", "counts"}
    assert first[0]["record"]["counts"] == {
        "feed": "anomalies",
        "status": ["open"],
        "started_within_hours": None,
        "site": "home",
        "system": None,
    }
    assert line["record"]["at"] == "2026-12-09T12:00:00.000000Z" == line["effective_at"]

    # Nothing changed, so nothing is recorded.
    assert pub.publish(NOW + timedelta(minutes=1)) == 0

    # An anomaly opens; one from two days ago is open still but not recent.
    anomaly(meta, NOW - timedelta(hours=1))
    anomaly(meta, NOW - timedelta(days=2))
    anomaly(meta, NOW - timedelta(hours=3), status="closed")
    later = NOW + timedelta(minutes=2)
    assert pub.publish(later) == 4  # two readings, and the two anomalies open
    after = feeds.changes(meta, "readings", "4")
    assert [x["cursor"] for x in after] == ["5", "6"]
    assert values(after) == {"horae:main:anomalies.open": 2, "horae:main:anomalies.opened_24h": 2}

    # An objective that is removed is retired, not dropped.
    meta.delete_objective(slo)
    assert pub.publish(later + timedelta(minutes=1)) == 2
    retired = feeds.changes(meta, "readings", "6")
    assert {x["op"] for x in retired} == {"retire"}
    snap = feeds.snapshot(meta, "readings")
    assert snap[-1]["cursor"] == "10" and snap[-1]["count"] == 4
    assert [x["op"] for x in snap[:-1]].count("retire") == 2

    # Asking again from an old cursor gives the same lines.
    assert feeds.changes(meta, "readings", "4")[:2] == after
    # A snapshot as of a past time is what was published then.
    assert feeds.snapshot(meta, "readings", NOW + timedelta(seconds=30)) == first
    assert feeds.snapshot(meta, "readings", NOW - timedelta(days=1))[-1]["cursor"] == "0"
    with pytest.raises(ValueError):
        feeds.changes(meta, "readings", "nope")


def test_a_publisher_restarted_carries_on(meta):
    standing = Standing()
    assert feeds.Publisher(meta, standing, "main", detecting=True).publish(NOW) == 2
    # A new process remembers what was last published.
    assert feeds.Publisher(meta, standing, "main", detecting=True).publish(NOW) == 0


def test_absent_is_said(meta):
    """With detection off, Horae does not know how many anomalies there are;
    an objective it cannot evaluate has no standing."""
    standing = Standing()
    limit = objective(meta, "cold", kind="limit")
    feeds.Publisher(meta, standing, "main", detecting=False).publish(NOW)
    assert values(feeds.snapshot(meta, "readings")) == {
        "horae:main:anomalies.open": None,
        "horae:main:anomalies.opened_24h": None,
        f"horae:main:objective.{limit}.standing": None,
    }


def test_feed_routes(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as c:
        rt = c.app.state.sites["default"]
        rt.feeds.publish(NOW)
        assert c.get("/feeds/v1/readings/snapshot").status_code == 401
        got = c.get("/feeds/v1/readings/snapshot", headers=AUTH)
        assert got.status_code == 200 and got.headers["content-type"].startswith("application/x-ndjson")
        lines = [json.loads(x) for x in got.text.splitlines()]
        assert lines[-1]["trailer"] and values(lines)["horae:default:anomalies.open"] is None
        assert c.get("/feeds/v1/readings/changes?after=0", headers=AUTH).text.count("\n") == 3
        empty = c.get("/feeds/v1/readings/changes?after=2", headers=AUTH).text
        assert [json.loads(x) for x in empty.splitlines()] == [
            {"feed": "readings", "v": 1, "trailer": True, "cursor": "2", "count": 0, "more": False}
        ]
        one = c.get("/feeds/v1/readings/changes?after=0&limit=1", headers=AUTH)
        page = [json.loads(x) for x in one.text.splitlines()]
        assert len(page) == 2 and page[-1]["more"] is True and page[-1]["cursor"] == page[0]["cursor"]
        assert c.get("/feeds/v1/readings/snapshot?as_of=2026-12-01", headers=AUTH).status_code == 200
        assert c.get("/feeds/v1/nothing/snapshot", headers=AUTH).status_code == 404
        for bad in (
            "changes?after=x",
            "changes?after=1&since=3",
            "changes",
            "changes?after=0&limit=0",
            "snapshot?as_of=soon",
            "snapshot?after=1",
        ):
            assert c.get(f"/feeds/v1/readings/{bad}", headers=AUTH).status_code == 400, bad
        assert c.post("/feeds/v1/readings/snapshot", headers=AUTH).status_code == 405


# -- service clients of the identity provider ------------------------------------------


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwks(key):
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {"keys": [public | {"kid": "k1", "alg": "RS256", "use": "sig"}]}


def token(key, **claims):
    now = int(time.time())
    body = {"iss": ISSUER, "iat": now, "exp": now + 3600} | claims
    return jwt.encode(body, key, algorithm="RS256", headers={"kid": "k1"})


def own(key, client, **more):
    """A client-credentials token as Pocket ID issues one: made out to the client."""
    return token(key, sub=f"client-{client}", aud=client, client_id=client, **more)


def test_service_clients_read_their_own_sites_feeds(tmp_path, key):
    path = tmp_path / "access.json"
    path.write_text(
        json.dumps(
            {
                "sites": {"rental": {}},
                "feed_readers": [{"client": "aletheia-rental", "site": "rental", "feeds": ["readings"]}],
                "tokens": [{"name": "connector", "token": "t-ingest", "roles": ["ingest"]}],
            }
        )
    )
    settings = make_settings(
        tmp_path / "data",
        access_file=str(path),
        oidc_issuer=ISSUER,
        feed_readers="aletheia=readings",
    )
    with TestClient(create_app(settings)) as c:
        c.app.state.access.verifier = oidc.Verifier(ISSUER, jwks=jwks(key))
        for site in ("default", "rental"):
            c.app.state.sites[site].feeds.publish(NOW)

        def read(tok, path="/feeds/v1/readings/snapshot"):
            return c.get(path, headers={"Authorization": f"Bearer {tok}"})

        mine = read(own(key, "aletheia"))
        assert mine.status_code == 200 and "horae:default:anomalies.open" in mine.text
        assert "horae:rental:" not in mine.text
        rental = read(own(key, "aletheia-rental"))
        assert rental.status_code == 200 and "horae:rental:anomalies.open" in rental.text
        # A token made out to Horae itself is accepted once an audience is set.
        assert read(token(key, sub="svc-1", aud="horae", azp="aletheia")).status_code == 401
        c.app.state.access.verifier = oidc.Verifier(ISSUER, "horae", jwks=jwks(key))
        assert read(token(key, sub="svc-1", aud="horae", azp="aletheia")).status_code == 200

        refused = {
            "not listed": own(key, "someone"),
            "a person at the client": token(key, sub="u-123", aud="aletheia", client_id="aletheia"),
            "a verified person": own(key, "aletheia", email="m@example.test", email_verified=True),
            "acting for someone": own(key, "aletheia", act={"sub": "x"}),
            "another issuer": own(key, "aletheia", iss="https://elsewhere.test"),
            "expired": own(key, "aletheia", exp=int(time.time()) - 3600),
            "made out elsewhere": token(key, sub="client-aletheia", aud="nomos", client_id="aletheia"),
        }
        for why, tok in refused.items():
            assert read(tok).status_code == 401, why
        # On the feeds alone: the rest of the API does not know the client.
        assert read(own(key, "aletheia"), "/v1/health").status_code == 401
        assert read(own(key, "aletheia"), "/v1/anomalies").status_code == 401
        # A Horae token without the read role may not read the feeds.
        assert read("t-ingest").status_code == 403
        assert c.get("/feeds/v1/readings/snapshot", headers=AUTH).status_code == 200


def test_feed_readers_are_checked(tmp_path):
    with pytest.raises(AccessError, match="HORAE_OIDC_ISSUER"):
        Access(make_settings(tmp_path, feed_readers="aletheia=readings"))
    with pytest.raises(AccessError, match="needs feeds"):
        Access(make_settings(tmp_path, feed_readers="aletheia=everything", oidc_issuer=ISSUER))
    with pytest.raises(AccessError, match="more than once"):
        Access(make_settings(tmp_path, feed_readers="a=readings;a=readings", oidc_issuer=ISSUER))
    path = tmp_path / "access.json"
    elsewhere = {"client": "a", "site": "elsewhere", "feeds": ["readings"]}
    path.write_text(json.dumps({"feed_readers": [elsewhere]}))
    with pytest.raises(AccessError, match="not declared"):
        Access(make_settings(tmp_path, access_file=str(path), oidc_issuer=ISSUER))
    assert Access(make_settings(tmp_path)).verifier is None


def test_anomalies_are_published_when_they_open_and_retired_when_they_close(meta):
    meta.upsert_entities(
        [
            {"id": "sensor.x", "kind": "host", "name": "NAS", "attributes": {"mac": "AA:BB:CC:00:11:22"}},
            {"id": "sensor.y", "kind": "host", "attributes": {"nomos_system": "sys_OTHER"}},
        ]
    )
    pub = feeds.Publisher(meta, Standing(), "main", detecting=True, system="sys_MAIN")
    first = anomaly(meta, NOW - timedelta(hours=1))
    second = meta.insert_anomaly(
        {
            "series": "reading:sensor.y",
            "entity": "sensor.y",
            "start_time": NOW.isoformat(),
            "end_time": NOW.isoformat(),
            "status": "open",
            "direction": "low",
            "peak_score": 4.5,
            "peak_time": NOW.isoformat(),
            "model": "baseline",
            "origin": "live",
        }
    )
    anomaly(meta, NOW - timedelta(hours=5), status="closed")  # closed before anyone published
    pub.publish(NOW)
    snap = [x for x in feeds.snapshot(meta, "anomalies") if not x.get("trailer")]
    assert [x["key"]["id"] for x in snap] == [f"horae:main:anomaly:{first}", f"horae:main:anomaly:{second}"]
    one, two = (x["record"] for x in snap)
    # The site's system is not the anomaly's: not known is published as null.
    assert one["system"] is None and one["site_system"] == "sys_MAIN"
    assert one["mac"] == "aa:bb:cc:00:11:22" and one["entity_name"] == "NAS"
    assert two["system"] == "sys_OTHER" and two["mac"] is None and two["end_time"] is None
    assert one["nomos_events"] is None  # no events given to look in
    assert snap[0]["effective_at"] == one["start_time"]
    # Both feeds share one sequence of cursors.
    cursors = [int(x["cursor"]) for x in snap]
    assert all(c > 2 for c in cursors)

    # An open anomaly growing is not news; its closing is.
    meta.update_anomaly(first, {"peak_score": 9.0})
    assert pub.publish(NOW + timedelta(minutes=1)) == 0
    end = (NOW + timedelta(minutes=30)).isoformat()
    meta.update_anomaly(first, {"status": "closed", "end_time": end})
    later = feeds.Publisher(meta, Standing(), "main", detecting=True, system="sys_MAIN")  # restarted
    later.publish(NOW + timedelta(minutes=31))
    (closed,) = [x for x in feeds.changes(meta, "anomalies", str(max(cursors)))]
    assert closed["op"] == "retire" and closed["record"]["status"] == "closed"
    assert closed["record"]["end_time"] == end == closed["effective_at"]
    assert closed["record"]["peak_score"] == 9.0
    assert len(feeds.snapshot(meta, "anomalies")) == 3  # the retired one stays


def test_with_detection_off_no_anomaly_is_retired(meta):
    anomaly(meta, NOW)
    feeds.Publisher(meta, Standing(), "main", detecting=True).publish(NOW)
    feeds.Publisher(meta, Standing(), "main", detecting=False).publish(NOW + timedelta(minutes=1))
    assert [x["op"] for x in feeds.changes(meta, "anomalies", "0")] == ["upsert"]


def test_the_feeds_keep_the_convention(tmp_path):
    """The family's conformance kit (FEED-CONVENTION v0.3, tests/feedcheck.py,
    a copy of mikecb/pallas conformance/), on both feeds."""
    import feedcheck

    with TestClient(create_app(make_settings(tmp_path))) as c:
        rt = c.app.state.sites["default"]
        rt.feeds.publish(NOW)
        rt.feeds.publish(NOW + timedelta(hours=1))

        def get(path, query, headers=AUTH):
            got = c.get(path, params=query, headers=headers)
            return got.status_code, got.text

        for feed in feeds.FEEDS:
            assert feedcheck.check_publisher(get, feed, anonymous=lambda p, q: get(p, q, {})) == [], feed


def test_entities_are_mapped_to_systems_by_the_site_s_rules(meta):
    """Issue #36: a site maps entities to Nomos systems by entity pattern,
    source, kind or area, without editing each entity; the entity's own
    attribute still wins, and no match is null."""
    pub = feeds.Publisher(
        meta,
        Standing(),
        "main",
        detecting=True,
        system="sys_MAIN",
        systems="entity:sensor.garage_*=sys_GARAGE; area:Kitchen=sys_KITCHEN; source:unifi=sys_NET",
    )

    def entity(id_, source="ha", kind="sensor", **attributes):
        return {"id": id_, "source": source, "kind": kind, "attributes": attributes}

    assert pub.system_of(entity("sensor.garage_door")) == "sys_GARAGE"
    assert pub.system_of(entity("sensor.fridge", area="kitchen")) == "sys_KITCHEN"
    assert pub.system_of(entity("aa:bb", source="unifi")) == "sys_NET"
    assert pub.system_of(entity("sensor.garage_x", nomos_system="sys_OWN")) == "sys_OWN"
    assert pub.system_of(entity("sensor.attic")) is None
    assert pub.system_of(None) is None
    for bad in ("sensor.*=sys_A", "room:x=sys_A", "entity:x=A", "entity:=sys_A"):
        with pytest.raises(ValueError, match="nomos_systems"):
            feeds.system_rules(bad)


def test_an_anomaly_names_the_nomos_changes_it_may_follow(meta, tmp_path):
    """nomos#104: the Nomos connector carries each inventory change's event
    id; an anomaly on the same entity soon after names it, so a reader of
    both feeds can see one event, not two."""
    from horae.store import EventStore
    from horae.store.events import EventRow

    events = EventStore(tmp_path / "e.duckdb")

    def change(at, entity, event_id, source="nomos"):
        return EventRow(
            time=at, received=at, source=source, entity=entity, kind="change", value=None,
            state=None, unit=None, message="asset.added", severity=None, template_id=None,
            attributes={"nomos_event": event_id}, backfill=False, resolution=None,
        )  # fmt: skip

    events.insert(
        [
            change(NOW - timedelta(minutes=30), "sensor.x", "evt_0007"),
            change(NOW - timedelta(hours=5), "sensor.x", "evt_0001"),  # long before
            change(NOW - timedelta(minutes=10), "sensor.z", "evt_0008"),  # another entity
            change(NOW - timedelta(minutes=5), "sensor.x", "evt_9999", source="ha"),  # not Nomos
        ],
        dedupe=False,
    )
    meta.upsert_entities([{"id": "sensor.x", "kind": "host", "attributes": {}}])
    pub = feeds.Publisher(meta, Standing(), "main", detecting=True, events=events, lookback=7200)
    anomaly(meta, NOW)
    pub.publish(NOW)
    (line,) = [x for x in feeds.snapshot(meta, "anomalies") if not x.get("trailer")]
    assert line["record"]["nomos_events"] == ["evt_0007"]
    events.close()


def test_readings_count_anomalies_for_each_system(meta):
    """Aletheia DESIGN 10.9: a condition of one system's operation can be
    measured, so open and recent anomalies are counted per Nomos system as
    well as for the site, each saying what it counts."""
    meta.upsert_entities([{"id": "sensor.x", "kind": "sensor", "attributes": {"nomos_system": "sys_NAS"}}])
    pub = feeds.Publisher(
        meta, Standing(), "home", detecting=True, systems="entity:sensor.garage_*=sys_GARAGE"
    )
    pub.publish(NOW)
    got = values(feeds.snapshot(meta, "readings"))
    # A system the rules name is counted from the start; one no anomaly is on yet is not.
    assert got["horae:home:system.sys_GARAGE.anomalies.open"] == 0
    assert "horae:home:system.sys_NAS.anomalies.open" not in got

    anomaly(meta, NOW - timedelta(hours=1))
    anomaly(meta, NOW - timedelta(days=2))
    pub.publish(NOW + timedelta(minutes=1))
    got = values(feeds.snapshot(meta, "readings"))
    assert got["horae:home:system.sys_NAS.anomalies.open"] == 2
    assert got["horae:home:system.sys_NAS.anomalies.opened_24h"] == 1
    assert got["horae:home:anomalies.open"] == 2
    line = {x["key"]["indicator"]: x for x in feeds.snapshot(meta, "readings") if not x.get("trailer")}
    assert line["horae:home:system.sys_NAS.anomalies.opened_24h"]["record"]["counts"] == {
        "feed": "anomalies",
        "status": None,
        "started_within_hours": 24,
        "site": "home",
        "system": "sys_NAS",
    }

    # Once published, a system's count falls to 0 rather than vanishing, after a restart too.
    for row in meta.list_anomalies(status="open"):
        meta.update_anomaly(row["id"], {"status": "closed"})
    later = feeds.Publisher(
        meta, Standing(), "home", detecting=True, systems="entity:sensor.garage_*=sys_GARAGE"
    )
    later.publish(NOW + timedelta(days=3))
    got = values(feeds.snapshot(meta, "readings"))
    assert got["horae:home:system.sys_NAS.anomalies.open"] == 0
    assert got["horae:home:system.sys_NAS.anomalies.opened_24h"] == 0

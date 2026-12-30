"""The Nomos connector: Nomos's inventory changes, sent to Horae as change
events, and its structure, declared as entities and relations."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from conftest import make_settings
from horae_kit import HoraeClient
from horae_kit.nomos import Follower, NomosError, NotGranted, fetch, to_events, to_topology
from test_connectors import serving

NOW = datetime.now(UTC).replace(microsecond=0)
DEVICE = {"item": "unifi:client:default/aa:bb:cc:00:11:22", "class": "Host", "type": "unifi_client",
          "label": "laptop", "mac": "AA:BB:CC:00:11:22"}  # fmt: skip


def line(cursor, type_, minutes=0, **more):
    at = (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
    record = {"type": type_, "system": "sys_01JE6Z3K8Q", "subject": None, "sources": []} | more
    return {"feed": "inventory-changes", "v": 1, "cursor": str(cursor), "op": "upsert",
            "recorded_at": at, "effective_at": at, "key": {"event": f"evt_{cursor:04d}"},
            "record": record}  # fmt: skip


def trailer(cursor, count):
    return {"feed": "inventory-changes", "v": 1, "trailer": True, "cursor": str(cursor), "count": count}


class Nomos:
    """Nomos's feed endpoints, for a reader with the right token."""

    def __init__(self):
        self.snapshot = [
            line(3, "system.confirmed", 600),
            line(4, "asset.added", 600, subject=DEVICE, initial=True),
            line(5, "system.attribute_changed", 300, attribute="criticality"),
        ]
        self.changes: list[dict] = []
        self.seen: list[str] = []
        self.page = 10_000

    structure: list[dict] | None = None  # None: this Nomos grants no structure feed

    def structure_feed(self, request: httpx.Request) -> httpx.Response:
        if self.structure is None:
            return httpx.Response(403)
        after = int(request.url.params.get("after", 0))
        if request.url.path.endswith("/snapshot"):
            latest = {json.dumps(x["key"]): x for x in self.structure}
            lines = sorted(latest.values(), key=lambda x: int(x["cursor"]))
        else:
            lines = [x for x in self.structure if int(x["cursor"]) > after]
        last = max([after, *(int(x["cursor"]) for x in self.structure)])
        tail = {"feed": "structure", "v": 1, "trailer": True, "cursor": str(last),
                "count": len(lines), "more": False}  # fmt: skip
        return httpx.Response(200, text="".join(json.dumps(x) + "\n" for x in [*lines, tail]))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != "Bearer nomos-token":
            return httpx.Response(401)
        if "/structure/" in request.url.path:
            return self.structure_feed(request)
        self.seen.append(f"{request.url.path}?{request.url.query.decode()}")
        if request.url.path.endswith("/snapshot"):
            lines = [*self.snapshot, trailer(5, len(self.snapshot))]
        else:
            after = int(request.url.params["after"])
            rest = [x for x in self.changes if int(x["cursor"]) > after]
            lines = rest[: self.page]
            last = int(lines[-1]["cursor"]) if lines else after
            lines.append(trailer(last, len(lines)) | {"more": len(rest) > len(lines)})
        return httpx.Response(200, text="".join(json.dumps(x) + "\n" for x in lines))


HUB = {"item": "unifi:client:default/aa:bb:cc:00:11:22", "class": "Host", "type": "unifi_client",
       "label": "hub", "mac": "AA:BB:CC:00:11:22", "systems": ["sys_01JE6Z3K8Q"]}  # fmt: skip
SWITCH = {"item": "unifi:device:default/aa:bb:cc:00:99:01", "class": "Host", "type": "unifi_device",
          "label": "switch", "mac": "aa:bb:cc:00:99:01", "systems": []}  # fmt: skip
UPLINK = SWITCH | {"item": "unifi:device:default/aa:bb:cc:00:99:02", "label": "core", "mac": None}


def edge(cursor, subject, verb, object_, *, rests_on="object", op="upsert"):
    at = NOW.isoformat().replace("+00:00", "Z")
    return {"feed": "structure", "v": 1, "cursor": str(cursor), "op": op,
            "recorded_at": at, "effective_at": at,
            "key": {"subject": subject["item"], "verb": verb, "object": object_["item"]},
            "record": {"verb": verb, "rests_on": rests_on, "subject": subject, "object": object_,
                       "sources": ["unifi"], "since": at,
                       "ended": at if op == "retire" else None}}  # fmt: skip


def test_structure_becomes_entities_and_relations():
    lines = [
        edge(1, HUB, "connects_to", SWITCH),
        edge(2, SWITCH, "connects_to", UPLINK, rests_on=None),  # peers: neither rests on the other
        edge(3, UPLINK, "contains", SWITCH, rests_on="subject"),
        edge(4, SWITCH, "part_of", UPLINK, op="retire"),
        {"feed": "structure", "v": 1, "trailer": True, "cursor": "4", "count": 4},
    ]
    entities, relations, cursor = to_topology(
        lines, entity_for=lambda end: "device.hub" if end["label"] == "hub" else None
    )
    switch, core = f"nomos:{SWITCH['item']}", f"nomos:{UPLINK['item']}"
    assert cursor == "4"
    # The hub is Horae's own entity and is not declared again.
    assert {e["id"]: (e["kind"], e["name"], e["source"]) for e in entities} == {
        switch: ("host", "switch", "nomos"), core: ("host", "core", "nomos"),
    }  # fmt: skip
    assert entities[0]["attributes"] == {"nomos_item": SWITCH["item"], "nomos_type": "unifi_device",
                                         "mac": "aa:bb:cc:00:99:01"}  # fmt: skip
    assert list(relations.values()) == [
        ["device.hub", "connects_to", switch],
        [switch, "peer_of", core],
        [core, "contains", switch],
        None,
    ]
    with pytest.raises(NomosError):
        to_topology([edge(1, HUB, "connects_to", SWITCH) | {"key": {"event": "evt_1"}}])


def test_events_name_the_device_by_its_mac_or_else_the_system():
    lines = [
        line(1, "system.confirmed"),
        line(2, "asset.added", subject=DEVICE, initial=True),
        line(3, "asset.added", subject=DEVICE, initial=False),
        line(4, "system.composition_changed", added=["Host"], removed=[]),
        trailer(4, 4),
    ]

    def entity_for(record):
        return "laptop" if (record["subject"] or {}).get("mac") else None

    events, cursor = to_events(lines, entity_for=entity_for)
    assert cursor == "4"
    assert [(e["entity"], e["message"]) for e in events] == [
        ("nomos:sys_01JE6Z3K8Q", "system sys_01JE6Z3K8Q confirmed in Nomos"),
        ("laptop", "laptop joined sys_01JE6Z3K8Q"),
        ("nomos:sys_01JE6Z3K8Q", "classes in sys_01JE6Z3K8Q changed: +Host"),
    ]
    assert all(e["kind"] == "change" and e["source"] == "nomos" for e in events)
    assert events[1]["attributes"] == {"nomos_event": "evt_0003", "nomos_type": "asset.added",
                                       "nomos_system": "sys_01JE6Z3K8Q", "nomos_item": DEVICE["item"],
                                       "mac": "AA:BB:CC:00:11:22"}  # fmt: skip
    only, _ = to_events(lines, types=["asset.*"])
    assert [e["attributes"]["nomos_event"] for e in only] == ["evt_0003"]


@pytest.mark.parametrize(
    "body",
    [
        [line(1, "system.confirmed")],  # no trailer: perhaps cut short
        [line(1, "system.confirmed"), trailer(1, 2)],  # fewer lines than it counts
        [{"feed": "findings", "v": 1, "trailer": True, "cursor": "1", "count": 0}],
    ],
)
def test_a_snapshot_that_is_not_whole_is_refused(body):
    text = "".join(json.dumps(x) + "\n" for x in body)
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    with pytest.raises(NomosError):
        fetch(http, "http://nomos", None, None)


def test_the_follower_sends_history_then_changes_and_keeps_its_place(tmp_path):
    tokens = frozenset({"nomos:connector-token", "me:owner-token"})
    settings = make_settings(tmp_path, tokens=tokens)
    nomos = Nomos()
    http = httpx.Client(transport=httpx.MockTransport(nomos))
    state = tmp_path / "horae-nomos.json"

    async def run(base):
        async with HoraeClient(base, "connector-token") as horae, HoraeClient(base, "owner-token") as me:
            await me.entities([{"id": "device_tracker.laptop", "kind": "host", "source": "ha",
                                "attributes": {"mac": "aa:bb:cc:00:11:22"}}])  # fmt: skip
            follower = Follower(horae, "http://nomos", lambda: "nomos-token", state, http=http)
            first = await follower.once()
            assert first == {"read": "snapshot", "sent": 2, "stored": 2, "cursor": "5"}
            assert json.loads(state.read_text()) == {"cursor": "5"}

            nomos.changes = [
                line(7, "asset.added", 1, subject=DEVICE, initial=False),
                line(8, "asset.removed", subject=DEVICE | {"label": "old-phone", "mac": None}, initial=False),
            ]
            nomos.page = 1  # one line a page: the follower asks again while Nomos says more
            second = await follower.once()
            assert second == {"read": "changes", "sent": 2, "stored": 2, "cursor": "8"}
            again = await follower.once()
            assert again == {"read": "changes", "sent": 0, "stored": 0, "cursor": "8"}
            assert nomos.seen == [
                "/feeds/v1/inventory-changes/snapshot?",
                "/feeds/v1/inventory-changes/changes?after=5",
                "/feeds/v1/inventory-changes/changes?after=7",
                "/feeds/v1/inventory-changes/changes?after=8",
            ]

            page = (await me.get("/v1/events", source="nomos", kind="change", limit=50))["events"]
            by_event = {e["attributes"]["nomos_event"]: e for e in page}
            assert set(by_event) == {"evt_0003", "evt_0005", "evt_0007", "evt_0008"}
            assert by_event["evt_0003"]["backfill"] and not by_event["evt_0007"]["backfill"]
            # The device Horae knows by its MAC is what the change is about.
            assert by_event["evt_0007"]["entity"] == "device_tracker.laptop"
            assert by_event["evt_0008"]["entity"] == "nomos:sys_01JE6Z3K8Q"

    with serving(settings) as base:
        asyncio.run(run(base))


def test_the_follower_declares_structure_and_takes_away_what_ends(tmp_path):
    tokens = frozenset({"nomos:connector-token", "me:owner-token"})
    settings = make_settings(tmp_path, tokens=tokens)
    nomos = Nomos()
    http = httpx.Client(transport=httpx.MockTransport(nomos))
    state = tmp_path / "horae-nomos.json"
    switch, core = f"nomos:{SWITCH['item']}", f"nomos:{UPLINK['item']}"

    async def run(base):
        async with HoraeClient(base, "connector-token") as horae, HoraeClient(base, "owner-token") as me:
            # A device's sensors carry its MAC too: the device is the one meant.
            await me.entities(
                [{"id": id_, "kind": kind, "source": "ha", "attributes": {"mac": "aa:bb:cc:00:11:22"}}
                 for id_, kind in (("a.sensor", "sensor"), ("device.hub", "device"),
                                   ("binary_sensor.hub_door", "opening"))]
            )  # fmt: skip
            follower = Follower(horae, "http://nomos", lambda: "nomos-token", state, http=http)
            # A Nomos that does not grant the feed is said so, and nothing is kept.
            with pytest.raises(NotGranted):
                await follower.structure()
            await follower.once()

            nomos.structure = [edge(11, HUB, "connects_to", SWITCH), edge(12, SWITCH, "connects_to", UPLINK)]
            first = await follower.structure()
            assert first == {"read": "snapshot", "declared": 2, "removed": 0, "cursor": "12"}

            async def relations():
                rows = await me.get("/v1/relations", limit=100)
                return {(r["subject"], r["predicate"], r["object"], r["source"]) for r in rows}

            # The hub is the entity Horae already has, by its MAC; it is left as it was.
            assert await relations() == {
                ("device.hub", "connects_to", switch, "nomos"),
                (switch, "connects_to", core, "nomos"),
            }
            assert (await me.get("/v1/entities/device.hub"))["source"] == "ha"
            assert (await me.get(f"/v1/entities/{switch}"))["name"] == "switch"
            # The cursor of the changes is kept beside it, untouched.
            kept = json.loads(state.read_text())
            assert kept["cursor"] == "5" and kept["structure_cursor"] == "12"

            # The hub moves to the core switch: one relation ends and one begins.
            nomos.structure += [
                edge(13, HUB, "connects_to", SWITCH, op="retire"),
                edge(14, HUB, "connects_to", UPLINK),
            ]
            second = await follower.structure()
            assert second == {"read": "changes", "declared": 1, "removed": 1, "cursor": "14"}
            assert await relations() == {
                ("device.hub", "connects_to", core, "nomos"),
                (switch, "connects_to", core, "nomos"),
            }
            again = await follower.structure()
            assert again == {"read": "changes", "declared": 0, "removed": 0, "cursor": "14"}
            # Horae reads it as what the hub rests on.
            from horae.group import Structure

            structure = Structure.build(
                await me.get("/v1/entities", limit=100), await me.get("/v1/relations", limit=100)
            )
            assert core in structure.over("reading:device.hub")

    with serving(settings) as base:
        asyncio.run(run(base))

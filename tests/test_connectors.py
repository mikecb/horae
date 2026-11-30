"""Operations, connector registration, and the connector kit against a real server."""

import asyncio
import contextlib
import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import numpy as np
import pytest
import uvicorn

from conftest import make_settings
from horae import operations, packs
from horae.api import create_app
from horae.connectors import ONLINE, ConnectorIn, Connectors
from horae.decide import Planner
from horae.operations import OperationError
from horae.store import MetaStore
from horae_kit import Connector, Forwarder, HoraeClient, HoraeError, Refuse, change, log, reading, state

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


def test_every_operation_is_checked_and_knows_its_undo():
    on = operations.make("set_state", entity="fan.attic", state="on")
    assert on == {"operation": "set_state", "entity": "fan.attic", "state": "on"}
    # Putting back means the same operation with what was there before.
    assert operations.undo_of(on, previous="off") == {**on, "state": "off"}
    assert operations.undo_of(on) is None  # nothing known to put back
    scaled = operations.make("scale", entity="svc.api", replicas=6)
    assert operations.undo_of(scaled, previous=3)["replicas"] == 3
    # Some are undone by their opposite, which needs no memory.
    cut = operations.make("isolate", entity="host.laptop")
    assert operations.undo_of(cut) == {"operation": "release", "entity": "host.laptop"}
    reverted = operations.make("revert_change", entity="svc.api", change="deploy-41")
    again = operations.undo_of(reverted)
    assert again["operation"] == "reapply_change" and operations.undo_of(again) == reverted
    # And one cannot be undone at all, so it can never be planned.
    assert operations.undo_of(operations.make("restart", entity="svc.api")) is None
    assert not operations.undoable("restart") and not operations.undoable("fly")
    assert all(operations.undoable(n) for n in operations.OPERATIONS if n != "restart")
    for bad in (
        lambda: operations.make("fly", entity="x"),
        lambda: operations.make("set_state", entity="x"),
        lambda: operations.make("set_state", entity="x", state="on", extra=1),
    ):
        with pytest.raises(OperationError):
            bad()


def test_a_connector_says_what_it_can_do_and_is_forgotten_when_quiet(tmp_path):
    meta = MetaStore(tmp_path / "meta.db")
    connectors = Connectors(meta)
    spec = ConnectorIn(
        system="home_assistant",
        parts=["events", "actions"],
        capabilities=[{"operation": "set_state", "entities": ["fan.*", "switch.pump"]}],
    ).model_dump()
    known = connectors.register("ha", spec, NOW)
    assert known["online"] and known["registered_at"] == known["last_seen"] == NOW.isoformat()
    connectors.register("unifi", {"system": "unifi", "parts": ["events"], "capabilities": []}, NOW)

    assert connectors.capable("set_state", "fan.attic", NOW) == ["ha"]
    assert connectors.capable("set_state", "switch.pump", NOW) == ["ha"]
    assert connectors.capable("set_state", "switch.other", NOW) == []
    assert connectors.capable("set_value", "fan.attic", NOW) == []

    # Registering again is the heartbeat; without it the connector is not counted on.
    later = NOW + timedelta(seconds=ONLINE + 1)
    assert connectors.capable("set_state", "fan.attic", later) == []
    assert connectors.registered("ha", "set_state", "fan.attic")  # but what it said stands
    assert not connectors.registered("unifi", "set_state", "fan.attic")
    again = connectors.register("ha", spec, later)
    assert again["registered_at"] == NOW.isoformat() and again["last_seen"] == later.isoformat()
    assert connectors.capable("set_state", "fan.attic", later) == ["ha"]
    assert [c["online"] for c in connectors.list(later)] == [True, False]

    for bad in (
        {"system": "x", "parts": ["actions"], "capabilities": [{"operation": "fly", "entities": ["*"]}]},
        {"system": "x", "parts": ["events"], "capabilities": [{"operation": "restart", "entities": ["*"]}]},
        {"system": "x", "parts": ["gossip"]},
        {"system": "x", "parts": ["actions"], "capabilities": [{"operation": "restart", "entities": []}]},
    ):
        with pytest.raises(ValueError):
            ConnectorIn(**bad)
    meta.close()


def test_a_lever_fits_by_the_kind_a_connector_declared(tmp_path):
    meta = MetaStore(tmp_path / "meta.db")
    planner = Planner(meta, packs.load())
    held = lambda entity: {"kind": "state", "entity": entity, "state": "on"}
    # An id from some other system says nothing by its shape...
    assert planner.lever_for(held("zwave-17")) is None
    # ...until its connector says what kind of thing it is.
    meta.upsert_entities([{"id": "zwave-17", "kind": "Switch", "source": "zwave"}])
    assert planner.lever_for(held("zwave-17")).id == "switchable"
    meta.upsert_entities([{"id": "contact-3", "kind": "opening", "source": "zwave"}])
    assert planner.lever_for(held("contact-3")).id == "opening"
    # Ids shaped like Home Assistant's still match with nothing declared.
    assert planner.lever_for(held("fan.attic")).id == "switchable"
    assert set(packs.kinds()) == {"physical", "reliability", "security"}
    assert "switch" in packs.kinds()["physical"]

    # Physical security: what watches and secures a place.
    assert {"motion", "camera", "lock", "siren", "tamper", "leak"} <= set(packs.kinds()["security"])
    assert planner.lever_for(held("binary_sensor.hall_motion")).id == "walk_test"
    # A motion sensor on a door looks like a door by its id, until it is declared.
    assert planner.lever_for(held("binary_sensor.front_door_motion")).id == "opening"
    meta.upsert_entities([{"id": "binary_sensor.front_door_motion", "kind": "motion", "source": "protect"}])
    assert planner.lever_for(held("binary_sensor.front_door_motion")).id == "walk_test"
    meta.upsert_entities([{"id": "protect-lock-1", "kind": "lock", "source": "protect"}])
    unlocked = {"kind": "state", "entity": "protect-lock-1", "state": "unlocked"}
    lock = planner.lever_for(unlocked)
    assert lock.id == "lock" and lock.remedy_for(unlocked) == "Lock {name}."
    # Nothing in this pack is set by a client: a lock is not unlocked, nor a siren
    # sounded, by a plan. A leak or a tamper report cannot be set at all, so has no lever.
    security = [lv for lv in packs.load() if lv.pack == "security"]
    assert security and not any(lv.actuated for lv in security)
    meta.upsert_entities([{"id": "protect-leak-1", "kind": "leak", "source": "protect"}])
    assert planner.lever_for(held("protect-leak-1")) is None

    # Network security: the things on a network that a finding can be about.
    assert {"network", "account", "policy"} <= set(packs.kinds()["security"])
    meta.upsert_entities(
        [
            {"id": "aa:bb:cc:00:11:22", "kind": "host", "source": "unifi"},
            {"id": "unifi-rule-7", "kind": "policy", "source": "unifi"},
            {"id": "unifi-admin-kim", "kind": "account", "source": "unifi"},
            {"id": "vlan-30", "kind": "network", "source": "unifi"},
        ]
    )
    connected = {"kind": "state", "entity": "aa:bb:cc:00:11:22", "state": "connected"}
    contain = planner.lever_for(connected)
    assert contain.id == "contain" and "Block {name}" in contain.remedy_for(connected)
    off = {"kind": "state", "entity": "unifi-rule-7", "state": "disabled"}
    assert planner.lever_for(off).id == "policy" and planner.lever_for(off).remedy_for(off)
    assert (
        planner.lever_for({"kind": "state", "entity": "unifi-admin-kim", "state": "active"}).id == "account"
    )
    # A rule with an id that says nothing is only matched once its kind is declared.
    assert planner.lever_for({"kind": "state", "entity": "unifi-rule-8", "state": "disabled"}) is None
    assert planner.lever_for(held("vlan-30")) is None  # nothing sets a whole network
    # Blocking a device is recommended, and done by a person: still nothing here is actuated.
    assert not any(lv.actuated for lv in packs.load() if lv.pack == "security")
    meta.close()


def test_event_helpers():
    at = datetime(2026, 11, 20, 12, tzinfo=UTC)
    assert reading("sensor.t", 21, source="s", time=at, unit="°C") == {
        "time": at.isoformat(),
        "source": "s",
        "entity": "sensor.t",
        "value": 21.0,
        "unit": "°C",
    }
    assert state("fan.a", "on", source="s", time=at)["state"] == "on"
    assert log("host.a", "disk full", source="s", severity="error")["kind"] == "log"
    assert change("svc.api", "deployed 41", source="s")["kind"] == "change"


def test_forwarder_keeps_events_through_an_outage():
    up, got = False, []

    def handler(request: httpx.Request) -> httpx.Response:
        if not up:
            raise httpx.ConnectError("down")
        import json

        events = json.loads(request.content)["events"]
        if any(e["entity"] == "bad" for e in events):
            return httpx.Response(422, json={"detail": "bad event"})
        got.extend(events)
        return httpx.Response(200, json={"accepted": len(events), "stored": len(events), "duplicates": 0})

    async def run():
        nonlocal up
        client = HoraeClient("http://horae", "t", transport=httpx.MockTransport(handler))
        f = Forwarder(client, batch=4, capacity=10, interval=5)
        for i in range(13):
            f.add(reading(f"s{i}", i, source="t"))
        # The oldest give way once the buffer is full, and are counted.
        assert f.waiting == 10 and f.dropped == 3
        assert not await f.flush() and f.waiting == 10 and f.failures == 1
        assert not await f.flush() and f.backoff() == 20
        up = True
        assert await f.flush() and f.waiting == 0 and f.sent == 10 and f.failures == 0
        assert [e["entity"] for e in got] == [f"s{i}" for i in range(3, 13)]  # in order, none twice
        # A batch Horae will never take is dropped, not retried for ever.
        f.add(reading("bad", 1, source="t"))
        assert await f.flush() and f.waiting == 0 and f.dropped == 4
        await client.close()

    asyncio.run(run())


@contextlib.contextmanager
def serving(settings):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(
        create_app(settings), host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=2
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def history(start):
    """Ten days in which a fan, on a fifth of the time, adds 150 W."""
    rng = np.random.default_rng(7)
    fan = rng.random(240) < 0.2
    for h in range(240):
        t = start + timedelta(hours=h)
        if h == 0 or fan[h] != fan[h - 1]:
            yield state("fan.attic", "on" if fan[h] else "off", source="t", time=t)
        for m in range(0, 60, 10):
            power = float(300 + 150 * fan[h] + rng.normal(0, 10))
            yield reading("sensor.power", power, source="t", time=t + timedelta(minutes=m))


def test_a_connector_built_from_the_kit_carries_out_an_approved_plan(tmp_path):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(days=10)
    tokens = frozenset({"me:owner-token", "ha:ha-token", "other:other-token"})
    settings = make_settings(tmp_path, actions="approve", tokens=tokens)
    device = {"fan.attic": "off"}
    allowed = {"fan.attic"}

    async def run(base):
        async with (
            HoraeClient(base, "owner-token") as me,
            HoraeClient(base, "ha-token") as ha,
            HoraeClient(base, "other-token") as other,
        ):
            assert (await ha.whoami())["name"] == "ha"
            connector = Connector(ha, system="home_assistant", version="0.3", parts=("events", "topology"))

            @connector.can("set_state", entities=["fan.*"], allowed=lambda a: a["entity"] in allowed)
            async def set_state(operation):
                if operation["state"] not in ("on", "off"):
                    raise Refuse("not a state this device has")
                before = device[operation["entity"]]
                device[operation["entity"]] = operation["state"]
                connector.send(state(operation["entity"], operation["state"], source="t"))
                return before

            assert await ha.backfill(history(start), chunk=700) == 240 * 6 + len(
                [e for e in history(start) if "state" in e]
            )
            await me.post(
                "/v1/rival-sets",
                {
                    "title": "power",
                    "effect": {"kind": "series", "series": "reading:sensor.power"},
                    "since": start.isoformat(),
                    "hypotheses": [
                        {"title": "fan", "condition": {"kind": "state", "entity": "fan.attic", "state": "on"}}
                    ],
                },
            )
            (rec,) = await me.get("/v1/recommendations")
            assert rec["executable"] is False  # nobody has said they can switch the fan

            known = await connector.register()
            assert known["name"] == "ha" and known["parts"] == ["actions", "events", "topology"]
            (rec,) = await me.get("/v1/recommendations")
            assert rec["executable"] is True

            begin = now - timedelta(hours=1)  # so that the first step is already due
            plan = await me.post(f"/v1/recommendations/{rec['id']}/approve", {"start": begin.isoformat()})
            steps = plan["actions"]
            due = await ha.due()
            assert [a["id"] for a in due] == [s["id"] for s in steps[:2]]

            # A token that registered nothing cannot take the work.
            with pytest.raises(HoraeError, match="has not registered"):
                await other.post(f"/v1/actions/{due[0]['id']}/claim")

            # The stream wakes the loop: no waiting for the next poll.
            names = []

            async def listen():
                async for name, _ in ha.stream():
                    names.append(name)
                    if name == "action.succeeded":
                        return

            listening = asyncio.create_task(listen())
            while "hello" not in names:
                await asyncio.sleep(0.02)
            assert await connector.actions.run_once() == 2
            await asyncio.wait_for(listening, 5)
            assert connector.actions.done == 2 and device["fan.attic"] == due[1]["operation"]["state"]
            assert await connector.forwarder.flush() and connector.forwarder.sent == 2
            done = await me.get("/v1/actions", recommendation_id=rec["id"], status="succeeded")
            assert [a["claimed_by"] for a in done] == ["ha", "ha"]
            assert done[0]["previous_state"] == "off"  # what the handler returned

            # Taken off the connector's own allow-list, the next step is refused,
            # which ends the plan; the restore that follows is refused too, and said so.
            allowed.clear()
            await me.post(f"/v1/recommendations/{rec['id']}/cancel")
            (back,) = await ha.due()
            assert back["kind"] == "restore"
            assert await connector.actions.run_once() == 1 and connector.actions.refused == 1
            refused = await me.get(f"/v1/actions/{back['id']}")
            assert refused["status"] == "refused" and "allow-list" in refused["note"]
            audit = await me.get("/v1/audit")
            assert {"ha", "me"} <= {e["actor"] for e in audit}

    with serving(settings) as base:
        asyncio.run(run(base))

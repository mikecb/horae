import json
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import make_settings
from horae import packs
from horae.act import TTL, ActionError, Actions
from horae.api import create_app
from horae.belief.service import Beliefs
from horae.connectors import Connectors
from horae.decide import Planner
from horae.store import EventStore, MetaStore
from test_belief import ev

BUCKET = 300
T0 = datetime(2026, 11, 2, tzinfo=UTC)
DAYS = 14
HOURS = DAYS * 24
END = T0 + timedelta(days=DAYS)
NOW = END + timedelta(minutes=10)


def hour(h, minutes=0):
    return T0 + timedelta(hours=int(h), minutes=minutes)


def power(h, level, rng):
    return [ev(hour(h, m), "sensor.power", value=float(level + rng.normal(0, 8))) for m in range(0, 60, 10)]


def build(tmp_path, mode="approve", extra_pack=None):
    """Power rises when the attic fan runs. A pump runs with a hidden load, so
    it looks like a cause without being one. Both are switchable."""
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    rng = np.random.default_rng(5)
    hidden = rng.random(HOURS) < 0.2
    fan = rng.random(HOURS) < 0.15
    rows = []
    for name, flags in (("fan.attic", fan), ("switch.pump", hidden)):
        rows += [
            ev(hour(i), name, state="on" if on else "off")
            for i, on in enumerate(flags)
            if i == 0 or on != flags[i - 1]
        ]
        rows.append(ev(END, name, state="off"))
    for h in range(HOURS):
        rows += power(h, 300 + 100 * hidden[h] + 80 * fan[h], rng)
    rows += [
        ev(hour(HOURS - 40), "gateway", message="firmware 4.1", kind="change"),
        ev(hour(3), "binary_sensor.back_door", state="on"),
        ev(hour(4), "binary_sensor.back_door", state="off"),
    ]
    events.insert(rows, dedupe=False)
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
    extra = None
    if extra_pack:
        (tmp_path / "packs").mkdir()
        (tmp_path / "packs" / "extra.json").write_text(json.dumps(extra_pack))
        extra = tmp_path / "packs"
    planner = Planner(meta, packs.load(extra), actions_enabled=mode == "approve")
    beliefs.on_evaluated = planner.plan
    actions = Actions(events, meta, beliefs, planner, mode)
    # A connector called "ha" has said it can switch things.
    planner.connectors = Connectors(meta)
    beat(actions, NOW)
    state = lambda entity, s="on": {"kind": "state", "entity": entity, "state": s}
    hyp = lambda title, cond: {
        "title": title,
        "condition": cond,
        "direction": "increases",
        "lag_min_seconds": 0,
        "lag_max_seconds": 0,
    }
    set_id = beliefs.create_set(
        {
            "title": "power",
            "effect": {"kind": "series", "series": "reading:sensor.power"},
            "since": T0,
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "anomaly_id": anomaly_id,
            "hypotheses": [hyp("fan", state("fan.attic")), hyp("pump", state("switch.pump"))],
        }
    )
    beliefs.evaluate(set_id, NOW)
    return events, meta, beliefs, actions, set_id, rng


@pytest.fixture
def building(tmp_path):
    world = build(tmp_path)
    yield world
    world[0].close()
    world[1].close()


HA = {
    "system": "home_assistant",
    "parts": ["events", "actions"],
    "capabilities": [{"operation": "set_state", "entities": ["fan.*", "switch.*", "valve.*"]}],
}


def beat(actions, now):
    """The connector says it is still there."""
    actions.planner.connectors.register("ha", HA, now)


def rec(meta, set_id, kind, name):
    return next(
        r
        for r in meta.list_recommendations(rival_set_id=set_id, status=None)
        if r["kind"] == kind and name in r["title"]
    )


def run(actions, events, action, now, outcome="succeeded", rng=None, load=None, **extra):
    """Play the client: claim an action, 'do' it, and report."""
    claimed = actions.claim(action["id"], "ha", now)
    assert claimed["status"] == "dispatched" and claimed["claimed_by"] == "ha"
    if outcome == "succeeded":
        op = action["operation"]
        events.insert([ev(now, op["entity"], state=op["state"])], dedupe=False)
    return actions.result(action["id"], outcome, "ha", now, **extra)


def test_only_declared_actuated_levers_are_executable(building):
    events, meta, beliefs, actions, set_id, rng = building
    assert rec(meta, set_id, "test", "fan.attic")["executable"] == 1
    assert rec(meta, set_id, "remedy", "pump")["executable"] == 1
    by_hand = beliefs.create_set(
        {
            "title": "by hand",
            "effect": {"kind": "series", "series": "reading:sensor.power"},
            "since": T0,
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "hypotheses": [
                {
                    "title": "door",
                    "condition": {"kind": "state", "entity": "binary_sensor.back_door", "state": "on"},
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                },
                {
                    "title": "update",
                    "condition": {"kind": "after", "time": hour(HOURS - 40)},
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                },
            ],
        }
    )
    beliefs.evaluate(by_hand, NOW)
    manual = []
    for h in meta.list_hypotheses(rival_set_id=by_hand):
        if h["kind"] == "cause":
            rec_id = meta.insert_recommendation(
                {
                    "rival_set_id": by_hand,
                    "hypothesis_id": h["id"],
                    "kind": "test",
                    "title": h["title"],
                    "reason": "r",
                    "plan": {"windows_held": 3, "windows_not_held": 3},
                    "score": 1.0,
                }
            )
            manual.append(meta.get_recommendation(rec_id))
    # A door is opened by hand, and a change is undone by hand.
    assert len(manual) == 2
    for by_hand_only in manual:
        with pytest.raises(ActionError, match="done by hand"):
            actions.approve(by_hand_only["id"], "me", NOW)
    with pytest.raises(KeyError):
        actions.approve(999, "me", NOW)


def test_actions_are_off_unless_enabled(tmp_path):
    events, meta, beliefs, actions, set_id, rng = build(tmp_path, mode="off")
    fan = rec(meta, set_id, "test", "fan.attic")
    # It says which anomaly it is about, not only which hypothesis it tests.
    assert fan["title"] == "Test whether fan.attic being on affects sensor.power"
    assert fan["reason"].startswith("The rise in sensor.power that began ")
    assert "(anomaly " in fan["reason"] and "One explanation, “fan”" in fan["reason"]
    assert fan["executable"] == 0
    with pytest.raises(ActionError, match="switched off"):
        actions.approve(fan["id"], "me", NOW)
    with pytest.raises(ValueError):
        Actions(events, meta, beliefs, None, "auto")
    events.close()
    meta.close()


def test_approved_test_runs_and_becomes_causal_evidence(building):
    events, meta, beliefs, actions, set_id, rng = building
    pump = rec(meta, set_id, "test", "pump")
    plan = actions.approve(pump["id"], "me", NOW)
    assert plan["recommendation"]["status"] == "approved"
    steps = plan["actions"]
    tests, restore = steps[:-1], steps[-1]
    n = pump["plan"]["windows_held"]
    # As many windows on as off, in random order, each starting on the hour;
    # then the pump is put back.
    assert n in (3, 6) and sorted(a["held"] for a in tests) == [False] * n + [True] * n
    assert [a["held"] for a in tests] != [True, False] * n
    assert [a["not_before"] for a in steps] == [
        (END + timedelta(hours=1 + i)).isoformat() for i in range(2 * n + 1)
    ]
    assert all(
        a["operation"]
        == {"operation": "set_state", "entity": "switch.pump", "state": "on" if a["held"] else "off"}
        for a in tests
    )
    assert restore["kind"] == "restore" and restore["operation"]["state"] == "off"
    assert all(
        a["undo_state"] == "off" and a["approved_by"] == "me" and a["lever"] == "physical/switchable"
        for a in steps
    )

    # Nothing is due yet, and a step cannot be claimed early.
    assert actions.due(NOW) == []
    with pytest.raises(ActionError, match="not due"):
        actions.claim(tests[0]["id"], "ha", NOW)
    # One plan per device at a time.
    with pytest.raises(ActionError, match="already acting"):
        actions.approve(rec(meta, set_id, "remedy", "pump")["id"], "me", NOW)

    for i, step in enumerate(tests):
        at = END + timedelta(hours=1 + i, seconds=20)
        assert [a["id"] for a in actions.due(at)] == [step["id"]]
        run(actions, events, step, at)
        # The pump does nothing to power; only the hidden load does.
        events.insert(power(HOURS + 1 + i, 300 + 100 * (rng.random() < 0.2), rng), dedupe=False)
    done_at = END + timedelta(hours=2 * n + 1, seconds=20)
    assert run(actions, events, restore, done_at)["status"] == "succeeded"

    assert meta.get_recommendation(pump["id"])["status"] == "done"
    spans = meta.list_interventions(rival_set_id=set_id)
    assert len(spans) == 2 * n and all(s["recommendation_id"] == pump["id"] for s in spans)
    assert spans[0]["since"] == (END + timedelta(hours=1)).isoformat()  # counted from when it was due
    hyp = next(h for h in meta.list_hypotheses(rival_set_id=set_id) if h["title"] == "pump")
    assert (hyp["status"], hyp["basis"]) == ("refuted", "interventional")

    events_logged = [e["event"] for e in reversed(meta.list_audit(recommendation_id=pump["id"]))]
    assert events_logged[0] == "plan.approved" and events_logged[-1] == "plan.done"
    assert events_logged.count("action.claimed") == 2 * n + 1
    assert events_logged.count("action.succeeded") == 2 * n + 1
    assert {e["actor"] for e in meta.list_audit()} == {"me", "ha", "horae"}


def test_failure_stops_the_plan_and_puts_the_device_back(building):
    events, meta, beliefs, actions, set_id, rng = building
    fan = rec(meta, set_id, "test", "fan.attic")
    steps = actions.approve(fan["id"], "me", NOW, start=END + timedelta(hours=2))["actions"]
    assert steps[0]["not_before"] == (END + timedelta(hours=2)).isoformat()
    t = END + timedelta(hours=2, minutes=1)
    run(actions, events, steps[0], t)
    failed = run(actions, events, steps[1], t + timedelta(hours=1), outcome="failed", note="device offline")
    assert failed["status"] == "failed" and failed["note"] == "device offline"

    after = meta.list_actions(recommendation_id=fan["id"])
    statuses = [a["status"] for a in after if a["kind"] == "test"]
    assert statuses == ["succeeded", "failed"] + ["cancelled"] * (len(statuses) - 2)
    undo = sorted((a for a in after if a["kind"] == "restore"), key=lambda a: a["id"])
    assert [a["status"] for a in undo] == ["cancelled", "approved"]  # the scheduled one, then one due now
    assert undo[1]["operation"]["state"] == "off" and actions.due(t + timedelta(hours=1)) == [undo[1]]
    r = meta.get_recommendation(fan["id"])
    assert r["status"] == "cancelled" and "device offline" in r["outcome"]
    # The stretch that was held stays as evidence; nothing is recorded for the rest.
    assert len(meta.list_interventions(rival_set_id=set_id)) == 1
    # A refusal by the client is handled the same way, and a restore can still be run.
    assert run(actions, events, undo[1], t + timedelta(hours=1))["status"] == "succeeded"


def test_cancel_and_halt(building):
    events, meta, beliefs, actions, set_id, rng = building
    fan, pump = rec(meta, set_id, "test", "fan.attic"), rec(meta, set_id, "test", "pump")
    fan_steps = actions.approve(fan["id"], "me", NOW)["actions"]
    actions.approve(pump["id"], "me", NOW)
    t = END + timedelta(hours=1, minutes=1)
    run(actions, events, fan_steps[0], t)

    # Cancelling a plan that has not touched anything just drops it.
    plan = actions.cancel(pump["id"], "me", t, "changed my mind")
    assert (
        plan["recommendation"]["status"] == "cancelled"
        and "changed my mind" in plan["recommendation"]["outcome"]
    )
    assert {a["status"] for a in plan["actions"]} == {"cancelled"}
    with pytest.raises(ActionError):
        actions.cancel(pump["id"], "me", t, None)

    # Halting stops the fan test midway and asks for the fan to be put back.
    assert actions.halt("me", t + timedelta(minutes=5), "guests arriving") == 1
    assert actions.halted()
    left = meta.list_actions(recommendation_id=fan["id"])
    assert sum(a["status"] == "cancelled" for a in left) == len(fan_steps) - 1
    (undo,) = [a for a in left if a["status"] == "approved"]
    assert undo["kind"] == "restore"
    # The stretch being held is cut short at the halt.
    (span,) = meta.list_interventions(rival_set_id=set_id)
    assert span["until"] == (t + timedelta(minutes=5)).isoformat()
    # While halted, nothing new is approved, but putting things back still goes ahead.
    with pytest.raises(ActionError, match="halted"):
        actions.approve(rec(meta, set_id, "remedy", "pump")["id"], "me", t + timedelta(minutes=6))
    assert actions.due(t + timedelta(minutes=6)) == [undo]
    run(actions, events, undo, t + timedelta(minutes=6))
    actions.resume("me")
    assert not actions.halted()
    assert [e["event"] for e in meta.list_audit(limit=1)] == ["actions.resumed"]


def test_remedy_and_rollback(building):
    events, meta, beliefs, actions, set_id, rng = building
    events.insert([ev(NOW - timedelta(minutes=2), "fan.attic", state="on")], dedupe=False)
    remedy = rec(meta, set_id, "remedy", "fan.attic")
    (action,) = actions.approve(remedy["id"], "me", NOW)["actions"]
    assert (
        action["kind"] == "remedy" and action["operation"]["state"] == "off" and action["undo_state"] == "on"
    )
    assert action["held"] is False and actions.due(NOW) == [action]
    done = run(actions, events, action, NOW, previous_state="on")
    assert done["previous_state"] == "on" and meta.get_recommendation(remedy["id"])["status"] == "done"
    (span,) = meta.list_interventions(rival_set_id=set_id)
    assert span["held"] is False and span["until"] == (NOW + timedelta(hours=6)).isoformat()

    back = actions.rollback(action["id"], "me", NOW + timedelta(hours=1))
    assert (
        back["kind"] == "rollback"
        and back["operation"]["state"] == "on"
        and back["rolls_back"] == action["id"]
    )
    with pytest.raises(ActionError, match="already"):
        actions.rollback(action["id"], "me", NOW + timedelta(hours=1))
    with pytest.raises(ActionError):
        actions.rollback(back["id"], "me", NOW + timedelta(hours=1))


def test_guards(tmp_path):
    pack = {
        "name": "physical",
        "levers": [
            {
                "id": "switchable",
                "match": {"kind": "state", "entity": ["switch.*", "fan.*", "valve.*"]},
                "how": "Switch it.",
                "effort": 1,
                "risk": "low",
                "actuated": True,
                "states": ["on", "off"],
                "max_per_day": 1,
                "remedy": {"on": "Turn {name} off."},
                "preconditions": [
                    {
                        "signal": {"kind": "exceeds", "series": "reading:sensor.power", "above": 1000},
                        "must_be": False,
                        "reason": "power draw is too high to add load",
                    }
                ],
            }
        ],
    }
    events, meta, beliefs, actions, set_id, rng = build(tmp_path, extra_pack=pack)
    fan = rec(meta, set_id, "test", "fan.attic")
    # A precondition that does not hold blocks approval, with its reason.
    events.insert([ev(NOW - timedelta(minutes=1), "sensor.power", value=1500.0)], dedupe=False)
    with pytest.raises(ActionError, match="too high to add load"):
        actions.approve(fan["id"], "me", NOW)
    later = NOW + timedelta(hours=1)
    events.insert(
        [
            ev(later - timedelta(minutes=8), "sensor.power", value=300.0),
            ev(later - timedelta(minutes=2), "sensor.power", value=300.0),
        ],
        dedupe=False,
    )
    # A connector that has gone quiet is not counted on.
    with pytest.raises(ActionError, match="no connector in touch"):
        actions.approve(fan["id"], "me", later)
    beat(actions, later)
    steps = actions.approve(fan["id"], "me", later)["actions"]

    # Nobody claims the first step: it expires, and the plan is dropped.
    due = datetime.fromisoformat(steps[0]["not_before"])
    assert actions.tick(due + timedelta(seconds=TTL - 5)) == 0
    assert actions.tick(due + timedelta(seconds=TTL + 5)) == 1
    assert meta.get_action(steps[0]["id"])["status"] == "expired"
    assert meta.get_recommendation(fan["id"])["status"] == "cancelled"
    assert not [a for a in meta.list_actions(recommendation_id=fan["id"]) if a["status"] == "approved"]

    # A claimed action that never reports back is treated as failed.
    remedy = rec(meta, set_id, "remedy", "fan.attic")
    events.insert([ev(later, "fan.attic", state="on")], dedupe=False)
    with pytest.raises(ActionError, match="its limit"):  # one plan a day for this device
        actions.approve(remedy["id"], "me", later + timedelta(hours=2))
    next_day = later + timedelta(days=1, hours=1)
    events.insert([ev(next_day - timedelta(minutes=3), "sensor.power", value=300.0)], dedupe=False)
    beat(actions, next_day)
    (action,) = actions.approve(remedy["id"], "me", next_day)["actions"]
    # A connector may only claim what it registered for.
    with pytest.raises(ActionError, match="has not registered"):
        actions.claim(action["id"], "stranger", next_day)
    actions.claim(action["id"], "ha", next_day)
    assert actions.tick(next_day + timedelta(seconds=TTL + 5)) == 1
    assert meta.get_action(action["id"])["status"] == "failed"

    # A device Horae has never seen the state of cannot be put back, so is not touched.
    set2 = beliefs.create_set(
        {
            "title": "x",
            "effect": {"kind": "series", "series": "reading:sensor.power"},
            "since": T0,
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "hypotheses": [
                {
                    "title": "valve",
                    "condition": {"kind": "state", "entity": "valve.unseen", "state": "on"},
                    "lag_min_seconds": 0,
                    "lag_max_seconds": 0,
                }
            ],
        }
    )
    beliefs.evaluate(set2, next_day)
    # What can be carried out follows the connectors in touch.
    assert rec(meta, set2, "test", "valve")["executable"]
    after = next_day + timedelta(days=1)
    assert actions.planner.refresh_executable(after) >= 1
    assert not rec(meta, set2, "test", "valve")["executable"]
    beat(actions, after)
    assert actions.planner.refresh_executable(after) >= 1
    assert rec(meta, set2, "test", "valve")["executable"]
    with pytest.raises(ActionError, match="has not seen the state"):
        actions.approve(rec(meta, set2, "test", "valve")["id"], "me", next_day)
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
    settings = make_settings(tmp_path, actions="approve", tokens=frozenset({"me:owner-token", "ha:ha-token"}))
    me, ha = {"Authorization": "Bearer owner-token"}, {"Authorization": "Bearer ha-token"}
    with TestClient(create_app(settings)) as c:
        assert c.get("/v1/health", headers={"Authorization": "Bearer me:owner-token"}).status_code == 401
        c.post("/v1/backfill", json={"events": events}, headers=ha)
        c.post(
            "/v1/rival-sets",
            headers=me,
            json={
                "title": "power",
                "effect": {"kind": "series", "series": "reading:sensor.power"},
                "since": start.isoformat(),
                "hypotheses": [
                    {"title": "fan", "condition": {"kind": "state", "entity": "fan.attic", "state": "on"}}
                ],
            },
        )
        (r,) = c.get("/v1/recommendations", headers=me).json()
        # Nothing has said it can switch the fan, so nothing can be approved.
        assert r["kind"] == "test" and r["executable"] is False
        assert c.post(f"/v1/recommendations/{r['id']}/approve", headers=me).status_code == 409
        spec = {"system": "home_assistant", "version": "1.2", "parts": ["events", "actions"]}
        bad = c.post(
            "/v1/connectors",
            headers=ha,
            json={**spec, "capabilities": [{"operation": "fly", "entities": ["*"]}]},
        )
        assert bad.status_code == 422
        caps = [{"operation": "set_state", "entities": ["fan.*"]}]
        known = c.post("/v1/connectors", headers=ha, json={**spec, "capabilities": caps}).json()
        assert known["name"] == "ha" and known["online"] and known["capabilities"] == caps
        assert [x["name"] for x in c.get("/v1/connectors", headers=me).json()] == ["ha"]
        assert c.get("/v1/health", headers=me).json()["connectors"] == {"ha": "online"}
        contract = c.get("/v1/contract", headers=me).json()
        assert "set_state" in {o["name"] for o in contract["operations"]}
        assert "switch" in contract["entity_kinds"]["physical"] and "actions" in contract["parts"]
        (r,) = c.get("/v1/recommendations", headers=me).json()
        assert r["executable"] is True

        begin = now - timedelta(hours=1)  # so that the first step is already due
        plan = c.post(f"/v1/recommendations/{r['id']}/approve", headers=me, json={"start": begin.isoformat()})
        assert plan.status_code == 200, plan.text
        steps = plan.json()["actions"]
        assert len(steps) == 7 and plan.json()["recommendation"]["status"] == "approved"
        assert c.post(f"/v1/recommendations/{r['id']}/approve", headers=me).status_code == 409

        due = c.get("/v1/actions", params={"due": True}, headers=ha).json()
        assert [a["id"] for a in due] == [s["id"] for s in steps[:2]]
        first = due[0]
        assert (
            c.post(f"/v1/actions/{first['id']}/result", headers=ha, json={"outcome": "succeeded"}).status_code
            == 409
        )
        assert c.post(f"/v1/actions/{first['id']}/claim", headers=ha).json()["claimed_by"] == "ha"
        assert c.post(f"/v1/actions/{first['id']}/claim", headers=ha).status_code == 409
        ok = c.post(
            f"/v1/actions/{first['id']}/result",
            headers=ha,
            json={"outcome": "succeeded", "previous_state": "off"},
        )
        assert ok.json()["status"] == "succeeded" and ok.json()["previous_state"] == "off"
        assert c.get(f"/v1/actions/{first['id']}", headers=me).json()["status"] == "succeeded"

        halted = c.post("/v1/actions/halt", headers=me, json={"note": "stop"}).json()
        assert halted == {"halted": True, "plans_stopped": 1}
        health = c.get("/v1/health", headers=me).json()["actions"]
        assert health == {"mode": "approve", "halted": True, "in_progress": 1}  # the restore
        assert c.get(f"/v1/recommendations/{r['id']}", headers=me).json()["status"] == "cancelled"
        assert c.post("/v1/actions/resume", headers=me).json() == {"halted": False}

        log = c.get("/v1/audit", headers=me).json()
        assert [e["event"] for e in log][:3] == ["actions.resumed", "plan.abandoned", "actions.halted"]
        assert {e["actor"] for e in log} == {"me", "ha"}
        assert (
            c.get("/v1/audit", params={"recommendation_id": r["id"]}, headers=me).json()[-1]["event"]
            == "plan.approved"
        )
        assert c.post("/v1/actions/999/claim", headers=ha).status_code == 404
        assert c.post("/v1/recommendations/999/approve", headers=me).status_code == 404
        assert (
            c.post(f"/v1/actions/{first['id']}/result", headers=ha, json={"outcome": "maybe"}).status_code
            == 422
        )

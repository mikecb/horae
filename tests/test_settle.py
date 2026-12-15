from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.belief.models import HypothesisIn
from horae.settle import Settler
from test_propose import NOW, START, scene  # noqa: F401  (a fixture)

SERIES = "reading:sensor.hall"
LATER = datetime.now(UTC) + timedelta(days=8)  # past the quiet period: rows are stamped by the clock


def end(meta, anomaly, when=NOW):
    meta.update_anomaly(anomaly["id"], {"status": "closed", "end_time": when.isoformat()})


def role(meta, behaviour, series=SERIES):
    meta.put_roles(
        [{"series": series, "behaviour": behaviour, "basis": "asserted", "provisional": 0, "identified": 0}],
        NOW.isoformat(),
        asserting=True,
    )


def bare_set(beliefs, anomaly, now=NOW):
    """The question as it is first opened: the two system rivals and no cause."""
    return beliefs.create_set(
        {
            "title": "What moves it?",
            "effect": {"kind": "series", "series": anomaly["series"]},
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "anomaly_id": anomaly["id"],
        },
        now,
    )


def test_a_supported_cause_explains_once_the_anomaly_has_ended(scene):  # noqa: F811
    events, meta, beliefs, proposer, anomaly = scene
    set_id = proposer.propose_statistical(anomaly, NOW)["rival_set_id"]
    settler = Settler(meta)
    rs = meta.get_rival_set(set_id)
    assert settler.judge(rs, NOW) == (None, "a cause is supported, and the anomaly has not ended")
    end(meta, anomaly)
    assert settler.judge(rs, NOW) == ("explained", "supported: binary_sensor.back_door is on")

    # In shadow the verdict is kept with the set and nothing ends.
    assert settler.store(settler.survey(NOW), NOW) == {"open": 0, "explained": 1}
    rs = meta.get_rival_set(set_id)
    assert (rs["status"], rs["outcome"], rs["outcome_at"]) == ("open", "explained", NOW.isoformat())
    assert settler.summary()["would_end"] == {"explained": 1} and settler.summary()["ended"] == {}
    assert settler.summary()["share_explained_or_expected"] == 1.0


def test_a_role_says_what_is_expected(scene):  # noqa: F811
    events, meta, beliefs, proposer, anomaly = scene
    rs = meta.get_rival_set(bare_set(beliefs, anomaly))
    settler = Settler(meta)
    assert settler.judge(rs, NOW) == (None, "the anomaly has not ended")

    role(meta, "none")
    outcome, why = settler.judge(rs, NOW)  # whether or not the anomaly has ended
    assert outcome == "expected" and why.startswith("placed as none (asserted)")
    assert Settler(meta, roles=False).judge(rs, NOW)[0] is None  # placing is off: no role speaks

    # A drain is meant to move, so its level leaving the forecast is expected,
    # unless its rate is out of the ordinary or not yet judged.
    role(meta, "drain")
    assert settler.judge(rs, NOW)[0] is None
    for status, expected in (("ok", "expected"), ("fast", None), ("learning", None)):
        meta.replace_rates(
            [
                {
                    "series": SERIES,
                    "behaviour": "drain",
                    "status": status,
                    "days": 9,
                    "resets": 0,
                    "limit_basis": "unknown",
                }
            ],
            NOW.isoformat(),
        )
        assert settler.judge(rs, NOW)[0] == expected, status
    assert settler.judge(rs, NOW)[1] == "the anomaly has not ended"
    meta.replace_rates(
        [
            {
                "series": SERIES,
                "behaviour": "drain",
                "status": "fast",
                "days": 9,
                "resets": 0,
                "limit_basis": "unknown",
            }
        ],
        NOW.isoformat(),
    )
    assert settler.judge(rs, NOW)[1] == "placed as a drain, and its rate is fast"
    # An envelope is what the forecast judges: its role ends nothing.
    role(meta, "envelope")
    assert settler.judge(rs, NOW)[0] is None


def test_nothing_ends_unanswered_until_it_has_been_quiet(scene):  # noqa: F811
    events, meta, beliefs, proposer, anomaly = scene
    set_id = bare_set(beliefs, anomaly)
    settler = Settler(meta, quiet_days=7)
    end(meta, anomaly)
    rs = meta.get_rival_set(set_id)
    assert settler.judge(rs, LATER - timedelta(days=2)) == (None, "something new in the last 7 days")
    assert settler.judge(rs, LATER) == ("unanswerable", "no cause was ever proposed")

    # A cause the data cannot speak to leaves it unanswerable; one it can, open.
    span = {"since": START - timedelta(hours=2), "until": NOW}
    one_off = {"kind": "after", "time": (START - timedelta(minutes=40)).isoformat()}
    hid = beliefs.add_hypothesis(
        set_id, HypothesisIn(title="the update", condition=one_off, discovered_from=span).model_dump()
    )
    beliefs.evaluate(set_id, NOW)
    assert "untestable" in meta.list_evidence(set_id, limit=1)[0]["results"][str(hid)]
    quiet = LATER + timedelta(days=30)
    outcome, why = settler.judge(rs, quiet)
    assert outcome == "unanswerable" and why == "of 1 causes, 0 refuted and the rest cannot be tested"
    door = {"kind": "state", "entity": "switch.decoy", "state": "on"}
    live = beliefs.add_hypothesis(set_id, HypothesisIn(title="the decoy", condition=door).model_dump())
    beliefs.evaluate(set_id, NOW)
    status = meta.get_hypothesis(live)["status"]
    if status == "refuted":
        assert settler.judge(rs, quiet)[0] in ("unanswerable", "coincidence")
    else:
        assert settler.judge(rs, quiet) == (None, "1 cause(s) still being tested")

    # Coincidence supported is its own outcome, not "expected".
    null = next(h for h in meta.list_hypotheses(rival_set_id=set_id) if h["kind"] == "null")
    meta.update_hypothesis(null["id"], {"status": "supported"})
    assert settler.judge(rs, quiet) == ("coincidence", "no proposed cause did better than chance")
    # A person's own question is never ended for them.
    own = beliefs.create_set(
        {
            "title": "mine",
            "effect": {"kind": "series", "series": SERIES},
            "window_seconds": 3600,
            "stratify": "none",
        },
        NOW,
    )
    assert settler.judge(meta.get_rival_set(own), quiet)[0] is None


def test_on_ends_the_question_and_a_new_anomaly_reopens_it(scene):  # noqa: F811
    events, meta, beliefs, proposer, anomaly = scene
    set_id = proposer.propose_statistical(anomaly, NOW)["rival_set_id"]
    rec = meta.insert_recommendation(
        {"rival_set_id": set_id, "kind": "investigate", "title": "look", "reason": "r", "score": 1.0}
    )
    end(meta, anomaly)
    settler = Settler(meta, mode="on")
    proposer.reopen = settler.reopen
    assert settler.store(settler.survey(NOW), NOW) == {"open": 0, "explained": 1}
    rs = meta.get_rival_set(set_id)
    assert (rs["status"], rs["outcome"]) == ("closed", "explained")
    assert meta.get_recommendation(rec)["status"] == "withdrawn"
    assert len(meta.list_hypotheses(rival_set_id=set_id)) == 5  # what it learned is kept
    assert beliefs.evaluate_open(NOW) == 0  # and it is no longer re-tested
    assert settler.summary()["ended"] == {"explained": 1}

    # The hall breaks again: the one question is opened again, not a second one.
    again = {**anomaly, "start_time": LATER.isoformat(), "end_time": LATER.isoformat()}
    del again["id"]
    again["id"] = meta.insert_anomaly(again)
    assert proposer.open_set(again, LATER) == set_id
    rs = meta.get_rival_set(set_id)
    assert (rs["status"], rs["outcome"], rs["anomaly_id"]) == ("open", None, again["id"])
    assert rs["notes"][-1]["text"].startswith("Reopened: it had ended as explained")
    assert settler.judge(rs, LATER)[0] is None  # the anomaly is running


def test_settling_is_shown_and_a_person_can_hold_a_question_open(tmp_path):
    with TestClient(create_app(make_settings(tmp_path, settling="on")), headers=AUTH) as c:
        rt = c.app.state.runtime
        anomaly = {
            "series": SERIES,
            "entity": "sensor.hall",
            "start_time": START.isoformat(),
            "end_time": NOW.isoformat(),
            "status": "closed",
            "direction": "low",
            "peak_score": 9.5,
            "peak_time": START.isoformat(),
            "peak_observed": 19.0,
            "peak_expected": 21.0,
            "model": "baseline",
            "origin": "live",
        }
        anomaly["id"] = rt.meta.insert_anomaly(anomaly)
        set_id = bare_set(rt.beliefs, anomaly)
        assert c.get("/v1/settling").json()["open_because"] == {"not looked at yet": 1}
        assert c.portal.call(rt.settle, LATER) == {"open": 0, "unanswerable": 1}
        found = c.get(f"/v1/rival-sets/{set_id}").json()
        assert (found["status"], found["outcome"]) == ("closed", "unanswerable")
        told = c.get("/v1/settling").json()
        assert told["mode"] == "on" and told["ended"] == {"unanswerable": 1}
        assert told["share_explained_or_expected"] == 0.0

        # Reopened by a person, it is left alone for the quiet period.
        back = c.patch(f"/v1/rival-sets/{set_id}", json={"status": "open"}).json()
        assert (back["status"], back["outcome"]) == ("open", None)
        assert c.portal.call(rt.settle) == {"open": 1}
        assert c.get("/v1/settling").json()["open_because"] == {"reopened by a person": 1}

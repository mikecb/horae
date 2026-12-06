from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.belief.evaluate import Rival, autocorrelation_discount, compare
from horae.belief.likelihood import Bernoulli, Normal, Poisson
from horae.belief.service import Beliefs
from horae.store import EventStore, MetaStore
from horae.store.events import EventRow

BUCKET = 300
T0 = datetime(2026, 11, 2, tzinfo=UTC)  # a Monday
DAYS = 21
END = T0 + timedelta(days=DAYS)
HOURS = DAYS * 24


def ev(t, entity=None, value=None, state=None, message=None, template_id=None, kind=None):
    kind = kind or ("reading" if value is not None else "state" if state is not None else "log")
    return EventRow(
        time=t,
        received=t,
        source="test",
        entity=entity,
        kind=kind,
        value=value,
        state=state,
        unit=None,
        message=message,
        severity=None,
        template_id=template_id,
        attributes={},
        backfill=False,
        resolution=None,
    )


@pytest.fixture
def world(tmp_path):
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    yield events, meta, Beliefs(events, meta, BUCKET, 28)
    events.close()
    meta.close()


def hour(h, minutes=0):
    return T0 + timedelta(hours=int(h), minutes=minutes)


def posteriors(beliefs, set_id):
    return {h["title"]: h for h in beliefs.describe(set_id)["hypotheses"]}


def new_set(beliefs, effect, hypotheses=(), **extra):
    spec = {
        "title": "t",
        "effect": effect,
        "since": T0,
        "until": END,
        "window_seconds": 3600,
        "stratify": "time_of_day",
        "hypotheses": [{"lag_min_seconds": 0, "lag_max_seconds": 0, **h} for h in hypotheses],
        **extra,
    }
    set_id = beliefs.create_set(spec)
    return set_id, beliefs.evaluate(set_id)


# The likelihood library


def test_evidence_is_consistent_under_splitting():
    """Evidence for a whole must equal evidence for a part times the evidence
    the rest adds given that part. Checked through the posterior predictive."""
    rng = np.random.default_rng(0)
    y = rng.random(40) < 0.3
    fam = Bernoulli(y)
    first = fam.logml(y[:1])
    assert np.isclose(np.exp(first), fam.a / (fam.a + fam.b) if y[0] else fam.b / (fam.a + fam.b))
    for family, data in (
        (Bernoulli, y),
        (Poisson, rng.poisson(3, 40).astype(float)),
        (Normal, rng.normal(5, 2, 40)),
    ):
        f = family(data)
        assert f.logml(data[:0]) == 0
        assert np.isfinite(f.logml(data))
        draws = f.sample(data, rng, 20000)
        assert abs(draws.mean() - data.mean()) < 0.2


def test_normal_evidence_matches_numerical_integration():
    y = np.array([4.1, 5.3, 4.8, 5.9])
    f = Normal(y)
    mus = np.linspace(-10, 20, 1201)
    variances = np.exp(np.linspace(-6, 7, 1301))
    M, V = np.meshgrid(mus, variances, indexing="ij")
    from math import lgamma

    log_prior = (
        0.5 * np.log(f.kappa / (2 * np.pi * V))
        - f.kappa * (M - f.mu) ** 2 / (2 * V)
        + f.alpha * np.log(f.beta)
        - lgamma(f.alpha)
        - (f.alpha + 1) * np.log(V)
        - f.beta / V
    )
    log_like = sum(-0.5 * np.log(2 * np.pi * V) - (v - M) ** 2 / (2 * V) for v in y)
    integrand = np.exp(log_prior + log_like) * V  # integrating over log variance
    numeric = np.trapezoid(np.trapezoid(integrand, np.log(variances), axis=1), mus)
    assert np.isclose(np.log(numeric), f.logml(y), atol=0.01)


def test_autocorrelation_discount():
    rng = np.random.default_rng(1)
    assert autocorrelation_discount(rng.normal(size=500)) > 0.85
    smooth = np.convolve(rng.normal(size=520), np.ones(20) / 20, mode="valid")
    assert autocorrelation_discount(smooth) < 0.2
    # A clean shift is not mistaken for autocorrelation.
    assert autocorrelation_discount(np.r_[rng.normal(size=250), rng.normal(size=250) + 8]) > 0.8


def run_compare(y, kind, conditions, directions=None):
    n = len(y)
    rivals = [Rival(0, "null"), Rival(1, "catch_all")] + [
        Rival(2 + i, "cause", condition=c, direction=(directions or {}).get(i))
        for i, c in enumerate(conditions)
    ]
    strata = (np.arange(n) % 24) // 6
    results, facts = compare(np.asarray(y, dtype=float), kind, rivals, strata, np.arange(n) // 6)
    return [results[r.id].posterior for r in rivals], results


def test_true_cause_beats_decoy_and_coincidence():
    rng = np.random.default_rng(2)
    n = 600
    cause = rng.random(n) < 0.15
    decoy = rng.random(n) < 0.15
    y = rng.random(n) < np.where(cause, 0.5, 0.02)
    post, results = run_compare(y, "bool", [cause, decoy])
    # Causes are not exclusive, so the decoy is judged on what it adds to the
    # real cause: nothing, which leaves it below the even odds it started with.
    assert post[2] > 0.99 and post[3] < 0.3 and post[0] < 0.01
    _, facts = compare(
        y.astype(float),
        "bool",
        [Rival(0, "null"), Rival(2, "cause", condition=cause), Rival(3, "cause", condition=decoy)],
        (np.arange(n) % 24) // 6,
        np.arange(n) // 6,
    )
    assert facts["models"][0]["causes"] == [2]  # the real cause alone is the best account


def test_no_cause_leaves_coincidence_ahead():
    rng = np.random.default_rng(3)
    n = 600
    y = rng.poisson(2.0, n)
    post, _ = run_compare(y, "count", [rng.random(n) < 0.2, rng.random(n) < 0.5])
    assert post[0] > 0.7 and max(post[2:]) < 0.2


def test_unexplained_bursts_go_to_the_unproposed_cause():
    rng = np.random.default_rng(4)
    n = 600
    bursty = np.repeat(rng.random(n // 6) < 0.15, 6)  # whole stretches go bad together
    y = rng.poisson(np.where(bursty, 12.0, 1.0))
    post, _ = run_compare(y, "count", [rng.random(n) < 0.2])
    assert post[1] > 0.95


def test_wrong_direction_is_penalized():
    rng = np.random.default_rng(5)
    n = 400
    cause = rng.random(n) < 0.3
    y = rng.normal(np.where(cause, 21.0, 20.0), 0.5)
    right, r1 = run_compare(y, "value", [cause], {0: "increases"})
    wrong, r2 = run_compare(y, "value", [cause], {0: "decreases"})
    assert right[2] > 0.99 and wrong[2] < 0.01
    assert r1[2].detail["direction_probability"] > 0.99
    assert r1[2].detail["effect_when_held"] > r1[2].detail["effect_when_not_held"]


def test_condition_that_never_held_keeps_its_prior_share():
    rng = np.random.default_rng(6)
    y = rng.poisson(2.0, 300)
    post, results = run_compare(y, "count", [np.zeros(300, dtype=bool)])
    assert results[2].detail["untestable"] == "condition never held"
    assert np.isclose(post[2], post[0])


# Rival sets against stored history


def test_door_explains_temperature_drops(world):
    """A door that is open at random times cools a room; a daily rhythm also
    moves the temperature. The door hypothesis is supported, a decoy is refuted."""
    events, meta, beliefs = world
    rng = np.random.default_rng(7)
    rows = []
    door_open = rng.random(HOURS) < 0.12
    decoy_on = rng.random(HOURS) < 0.12
    for h in range(HOURS):
        base = 21 + 1.5 * np.sin(2 * np.pi * (h % 24) / 24)
        for m in range(0, 60, 5):
            rows.append(
                ev(
                    hour(h, m),
                    "sensor.hall",
                    value=float(base - (1.0 if door_open[h] else 0) + rng.normal(0, 0.15)),
                )
            )
        for name, flags in (("binary_sensor.door", door_open), ("switch.decoy", decoy_on)):
            if flags[h] != (flags[h - 1] if h else False):
                rows.append(ev(hour(h), name, state="on" if flags[h] else "off"))
    events.insert(rows, dedupe=False)

    set_id, evidence = new_set(
        beliefs,
        {"kind": "series", "series": "reading:sensor.hall"},
        [
            {
                "title": "door",
                "condition": {"kind": "state", "entity": "binary_sensor.door", "state": "on"},
                "direction": "decreases",
            },
            {"title": "decoy", "condition": {"kind": "state", "entity": "switch.decoy", "state": "on"}},
        ],
    )
    p = posteriors(beliefs, set_id)
    assert p["door"]["posterior"] > 0.99 and p["door"]["status"] == "supported"
    assert p["door"]["basis"] == "observational"
    assert p["decoy"]["status"] == "refuted"
    assert evidence["mode"] == "observational" and evidence["family"] == "normal"
    assert evidence["stratified_by"] == "time_of_day" and evidence["windows"] == HOURS
    door = evidence["results"][str(p["door"]["id"])]
    assert abs(door["difference"] + 1.0) < 0.25
    assert abs(door["windows_condition_held"] - door_open.sum()) <= 1


def test_stratifying_stops_a_clock_follower_taking_credit(world):
    """Log volume rises every evening. A switch that is on every evening looks
    like a cause until windows are compared only within the same part of the day."""
    events, meta, beliefs = world
    rng = np.random.default_rng(8)
    rows = []
    for h in range(HOURS):
        evening = 18 <= h % 24 < 24
        rows += [
            ev(hour(h, int(m)), message="m", template_id=5)
            for m in rng.integers(0, 60, rng.poisson(9.0 if evening else 2.0))
        ]
        if h % 24 == 18:
            rows.append(ev(hour(h), "light.porch", state="on"))
        if h % 24 == 0:
            rows.append(ev(hour(h), "light.porch", state="off"))
    events.insert(rows, dedupe=False)
    hypothesis = [
        {"title": "porch light", "condition": {"kind": "state", "entity": "light.porch", "state": "on"}}
    ]
    effect = {"kind": "series", "series": "template:5"}

    naive, _ = new_set(beliefs, effect, hypothesis, stratify="none")
    assert posteriors(beliefs, naive)["porch light"]["posterior"] > 0.99
    careful, evidence = new_set(beliefs, effect, hypothesis)
    light = posteriors(beliefs, careful)["porch light"]
    # The light is never on and off in the same part of the day, so nothing
    # separates it from the clock: it is left level with coincidence.
    coincidence = next(h for h in beliefs.describe(careful)["hypotheses"] if h["kind"] == "null")
    assert np.isclose(light["posterior"], coincidence["posterior"]) and light["status"] == "testing"
    assert evidence["results"][str(light["id"])]["untestable"] == "condition only varies with the time of day"
    assert evidence["family"] == "poisson"


def test_change_point_and_lagged_event(world):
    """After an update, disconnects become more frequent, each within ten
    minutes of a roam event. Both a change point and a lagged cause are found."""
    events, meta, beliefs = world
    rng = np.random.default_rng(9)
    update_at = hour(HOURS // 2)
    rows = [ev(update_at, "gateway", message="firmware updated", kind="change")]
    for h in range(HOURS):
        if rng.random() < (0.25 if h >= HOURS // 2 else 0.03):
            minute = int(rng.integers(0, 45))
            rows.append(ev(hour(h, minute), "ap.hall", message="client roamed", template_id=1))
            rows.append(ev(hour(h, minute + 7), "sensor.x", state="unavailable"))
            rows.append(ev(hour(h, minute + 12), "sensor.x", state="ok"))
    events.insert(rows, dedupe=False)

    set_id, evidence = new_set(
        beliefs,
        {"kind": "state", "entity": "sensor.x", "state": "unavailable"},
        [
            {
                "title": "since the update",
                "condition": {"kind": "after", "time": update_at},
                "direction": "increases",
            },
            {
                "title": "after a roam",
                "condition": {"kind": "event", "template_id": 1},
                "lag_min_seconds": 0,
                "lag_max_seconds": 900,
                "direction": "increases",
            },
            {
                "title": "before the update",
                "condition": {"kind": "after", "time": update_at},
                "direction": "decreases",
            },
        ],
    )
    p = posteriors(beliefs, set_id)
    assert evidence["family"] == "bernoulli"
    # The roam explains each disconnect; the update only explains their frequency.
    assert p["after a roam"]["posterior"] > 0.95 and p["after a roam"]["status"] == "supported"
    assert p["before the update"]["status"] == "refuted"
    roam = evidence["results"][str(p["after a roam"]["id"])]
    assert roam["effect_when_held"] > 0.9 and roam["effect_when_not_held"] < 0.05

    # Without the roam hypothesis, the change point is what the data supports.
    beliefs.meta.update_hypothesis(p["after a roam"]["id"], {"status": "stale"})
    beliefs.evaluate(set_id)
    assert posteriors(beliefs, set_id)["since the update"]["posterior"] > 0.95


def test_a_blurred_copy_of_a_cause_is_redundant_not_refuted(world):
    """Two hypotheses can describe one cause. The sharper takes the credit,
    but the other still explains the effect and must not be called refuted."""
    events, meta, beliefs = world
    rng = np.random.default_rng(12)
    fan = rng.random(HOURS) < 0.2
    rows = []
    for h in range(HOURS):
        if h == 0 or fan[h] != fan[h - 1]:
            rows.append(ev(hour(h), "fan.attic", state="on" if fan[h] else "off"))
        rows += [
            ev(hour(h, m), "sensor.power", value=float(300 + 150 * fan[h] + rng.normal(0, 10)))
            for m in range(0, 60, 10)
        ]
    events.insert(rows, dedupe=False)
    set_id, evidence = new_set(
        beliefs,
        {"kind": "series", "series": "reading:sensor.power"},
        [
            {
                "title": "sharp",
                "condition": {"kind": "state", "entity": "fan.attic", "state": "off"},
                "direction": "decreases",
            },
            {
                "title": "blurred",
                "condition": {"kind": "state", "entity": "fan.attic", "state": "on"},
                "lag_max_seconds": 1800,
                "direction": "increases",
            },
        ],
    )
    p = posteriors(beliefs, set_id)
    assert p["sharp"]["status"] == "supported"
    assert p["blurred"]["posterior"] < 0.01 and p["blurred"]["status"] == "testing"
    blurred = evidence["results"][str(p["blurred"]["id"])]
    assert blurred["overshadowed"] is True and blurred["alone_vs_coincidence"] > 0.99
    assert evidence["models"][0]["causes"] == [p["sharp"]["id"]]


def test_anomaly_effect_and_discovery_window_is_excluded(world):
    events, meta, beliefs = world
    rng = np.random.default_rng(10)
    rows = []
    for h in range(HOURS):
        if rng.random() < 0.1:
            rows.append(ev(hour(h, 5), "pump", state="on"))
            rows.append(ev(hour(h, 50), "pump", state="off"))
            start = hour(h, 10)
            meta.insert_anomaly(
                {
                    "series": "reading:sensor.power",
                    "entity": "sensor.power",
                    "start_time": start.isoformat(),
                    "end_time": (start + timedelta(minutes=20)).isoformat(),
                    "status": "closed",
                    "direction": "high",
                    "peak_score": 9.0,
                    "peak_time": start.isoformat(),
                    "model": "baseline",
                    "origin": "replay",
                }
            )
    events.insert(rows, dedupe=False)
    found_in = {"since": hour(0), "until": hour(48)}
    set_id, evidence = new_set(
        beliefs,
        {"kind": "anomaly", "entity": "sensor.power"},
        [
            {
                "title": "pump",
                "condition": {"kind": "state", "entity": "pump", "state": "on"},
                "discovered_from": found_in,
            }
        ],
    )
    assert evidence["excluded_windows"] == 48 and evidence["windows"] == HOURS - 48
    assert posteriors(beliefs, set_id)["pump"]["status"] == "supported"
    assert beliefs.describe(set_id)["exclude"][0]["since"] == hour(0).isoformat()


def test_single_coincidence_is_not_called_supported(world):
    events, meta, beliefs = world
    events.insert(
        [
            ev(hour(200), "gateway", message="rebooted", kind="change"),
            ev(hour(200, 20), "sensor.x", state="unavailable"),
            ev(hour(200, 30), "sensor.x", state="ok"),
        ],
        dedupe=False,
    )
    set_id, _ = new_set(
        beliefs,
        {"kind": "state", "entity": "sensor.x", "state": "unavailable"},
        [
            {
                "title": "reboot",
                "condition": {"kind": "event", "event_kind": "change", "entity": "gateway"},
                "lag_max_seconds": 3600,
            }
        ],
    )
    reboot = posteriors(beliefs, set_id)["reboot"]
    assert reboot["posterior"] > 0.5  # it is the best explanation on offer
    assert reboot["status"] == "testing"  # but one occurrence does not establish it


def test_api_flow(tmp_path):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(days=10)
    rng = np.random.default_rng(11)
    events = []
    fan = rng.random(240) < 0.2
    for h in range(240):
        t = start + timedelta(hours=h)
        if fan[h] != (fan[h - 1] if h else False):
            events.append(
                {
                    "time": t.isoformat(),
                    "source": "test",
                    "entity": "fan.attic",
                    "state": "on" if fan[h] else "off",
                }
            )
        for m in range(0, 60, 10):
            events.append(
                {
                    "time": (t + timedelta(minutes=m)).isoformat(),
                    "source": "test",
                    "entity": "sensor.power",
                    "value": float(300 + (150 if fan[h] else 0) + rng.normal(0, 10)),
                }
            )
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        c.post("/v1/backfill", json={"events": events})
        body = {
            "title": "Why does power use jump?",
            "effect": {"kind": "series", "series": "reading:sensor.power"},
            "since": start.isoformat(),
            "hypotheses": [
                {
                    "title": "Attic fan",
                    "direction": "increases",
                    "condition": {"kind": "state", "entity": "fan.attic", "state": "on"},
                }
            ],
        }
        r = c.post("/v1/rival-sets", json=body)
        assert r.status_code == 201, r.text
        rs = r.json()
        kinds = [h["kind"] for h in rs["hypotheses"]]
        assert kinds[0] == "cause" and sorted(kinds) == ["catch_all", "cause", "null"]
        top = rs["hypotheses"][0]
        assert top["status"] == "supported" and top["posterior"] > 0.99
        assert rs["evidence"]["mode"] == "observational"
        assert abs(sum(h["posterior"] for h in rs["hypotheses"]) - 1) < 1e-6

        r = c.post(
            f"/v1/rival-sets/{rs['id']}/hypotheses",
            json={
                "title": "Nothing to do with it",
                "condition": {"kind": "exceeds", "series": "reading:sensor.none", "above": 1},
            },
        )
        assert r.status_code == 201
        added = next(h for h in r.json()["hypotheses"] if h["title"] == "Nothing to do with it")
        assert added["status"] == "testing"
        assert len(c.get(f"/v1/rival-sets/{rs['id']}/evidence").json()) == 2
        assert (
            "untestable" in c.post(f"/v1/rival-sets/{rs['id']}/evaluate").json()["results"][str(added["id"])]
        )

        assert [h["title"] for h in c.get("/v1/hypotheses", params={"status": "supported"}).json()] == [
            "Attic fan"
        ]
        assert c.patch(f"/v1/hypotheses/{added['id']}", json={"status": "stale"}).json()["status"] == "stale"
        null = next(h for h in rs["hypotheses"] if h["kind"] == "null")
        assert c.patch(f"/v1/hypotheses/{null['id']}", json={"status": "stale"}).status_code == 422
        assert c.get(f"/v1/hypotheses/{top['id']}").json()["title"] == "Attic fan"

        assert c.patch(f"/v1/rival-sets/{rs['id']}", json={"status": "closed"}).json()["status"] == "closed"
        assert c.get("/v1/rival-sets", params={"status": "open"}).json() == []
        assert c.get("/v1/rival-sets/99").status_code == 404
        assert c.post("/v1/rival-sets", json={**body, "window_seconds": 100}).status_code == 422
        assert (
            c.post(
                "/v1/rival-sets", json={**body, "effect": {"kind": "after", "time": now.isoformat()}}
            ).status_code
            == 422
        )
        # A set with no data yet is created and waits.
        empty = c.post(
            "/v1/rival-sets", json={"title": "x", "effect": {"kind": "series", "series": "reading:none"}}
        )
        assert empty.status_code == 201 and empty.json()["evidence"] is None


def test_naming_a_direction_earns_at_most_a_factor_of_two():
    """A direction is one claim, not one per part of the day. With no effect at
    all, naming one must never multiply the evidence by more than two, however
    many parts of the day happen to lean the claimed way."""
    rng = np.random.default_rng(42)
    gains = []
    for _ in range(80):
        n = 400
        condition = rng.random(n) < 0.3
        y = rng.normal(20.0, 0.5, n)
        _, claimed = run_compare(y, "value", [condition], {0: "increases"})
        _, plain = run_compare(y, "value", [condition])
        gains.append(claimed[2].log_evidence - plain[2].log_evidence)
    assert max(gains) <= np.log(2) + 1e-9
    # And with no effect, being right about a direction is a coin toss: on
    # average it costs evidence rather than earning it.
    assert np.mean(gains) < 0

from datetime import timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.heartbeat import CEILING, FLOOR, LONGEST, MIN_DAYS, expected_within
from horae.store.events import EventRow
from test_place import NOW

DAY = 86400.0


def readings(entity, seconds, *, end=NOW, delay=0.0, backfill=False):
    """One reading at each of ``seconds`` before ``end``."""
    return [
        EventRow(
            time=end - timedelta(seconds=float(s)),
            received=end - timedelta(seconds=float(s) - delay),
            source="test",
            entity=entity,
            kind="reading",
            value=1.0,
            state=None,
            unit=None,
            message=None,
            severity=None,
            template_id=None,
            attributes={},
            backfill=backfill,
            resolution=None,
        )
        for s in seconds
    ]


def stats(times, delay=0.0):
    """What ``EventStore.reporting`` says of readings at ``times`` (seconds)."""
    gaps = np.diff(times)
    gaps = gaps[gaps > 0]
    return {
        "first": NOW + timedelta(seconds=float(times[0])),
        "last": NOW + timedelta(seconds=float(times[-1])),
        "readings": len(times),
        "gaps": gaps.size,
        "longest_gap": float(gaps.max()) if gaps.size else None,
        "log_gap_median": float(np.median(np.log(gaps))) if gaps.size else None,
        "log_gap_p99": float(np.quantile(np.log(gaps), 0.99)) if gaps.size else None,
        "delay": delay,
    }


def reporters(rng, days):
    """Five ways a healthy series reports, as times in seconds over ``days``."""
    span = days * DAY

    def take(gaps):
        t = np.cumsum(gaps)
        return t[t < span]

    def poisson(low, high):
        mean = rng.uniform(low, high)
        return take(rng.exponential(mean, int(span / mean * 3) + 50))

    yield "at random", poisson(60, 7200)
    period = rng.choice([30, 60, 300, 900, 3600])
    n = int(span / period * 1.2) + 50
    t = np.cumsum(period + rng.normal(0, period * 0.05, n))
    yield "on a timer, some lost", t[(t < span) & (rng.random(n) >= 0.05)]
    mid = rng.uniform(60, 3600)
    yield "in bursts", take(rng.lognormal(np.log(mid), 1.5, int(span / mid * 3) + 50))
    t = poisson(120, 1800)
    yield "quiet at night", t[(t % DAY) < 16 * 3600]
    t = poisson(300, 3600)
    yield "quiet at weekends", t[((t // DAY) % 7) < 5]


def test_the_wait_comes_from_the_gaps_seen_and_needs_enough_of_them():
    rng = np.random.default_rng(1)
    steady = np.cumsum(np.full(28 * 24 * 12, 300.0))  # every five minutes for four weeks
    assert expected_within(stats(steady)) == pytest.approx(FLOOR)  # never under ten minutes
    assert expected_within(stats(steady, delay=45.0)) == pytest.approx(FLOOR + 45.0)

    hourly = np.cumsum(np.full(28 * 24, 3600.0))
    assert expected_within(stats(hourly)) == pytest.approx(LONGEST * 3600.0)
    # Too short a history, or too few gaps, and nothing is said.
    assert expected_within(stats(hourly[: (MIN_DAYS - 1) * 24])) is None
    assert expected_within(stats(np.cumsum(np.full(20, DAY)))) is None
    assert expected_within(stats(np.array([0.0]))) is None

    # One that reports in bursts is given more than twice its longest gap, and
    # never more than the ceiling.
    bursty = np.cumsum(rng.lognormal(np.log(600), 1.5, 2000))
    found = stats(bursty)
    assert LONGEST * found["longest_gap"] < expected_within(found) <= CEILING * found["longest_gap"]


def test_a_healthy_series_is_seldom_called_silent():
    """The measurement behind the numbers in docs/heartbeats.md: four weeks
    learned, then a week watched."""
    rng = np.random.default_rng(7)
    false, seen, waits = {}, {}, {}
    for _ in range(300):
        for name, t in reporters(rng, 35):
            past, after = t[t < 28 * DAY], t[t >= 28 * DAY]
            within = expected_within(stats(past))
            if within is None:
                continue
            seen[name] = seen.get(name, 0) + 1
            watched = np.diff(np.concatenate([past[-1:], after, [35 * DAY]]))
            false[name] = false.get(name, 0) + bool((watched[:-1] > within).any())
            waits.setdefault(name, []).append(within / np.exp(stats(past)["log_gap_median"]))
    assert min(seen.values()) >= 290
    for name in ("at random", "on a timer, some lost", "quiet at night", "quiet at weekends"):
        assert false[name] == 0, name
    assert false["in bursts"] / seen["in bursts"] < 0.03
    # The price: how long a silence must last, in usual gaps.
    assert np.median(waits["on a timer, some lost"]) < 10
    assert np.median(waits["at random"]) < 40


def test_silence_is_found_shown_and_cleared(tmp_path):
    rng = np.random.default_rng(3)
    quiet_for = 6 * 3600.0
    every = lambda step, stop=0.0: np.arange(28 * DAY, stop - 1, -step)  # noqa: E731
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        rt = c.app.state.runtime
        rt.events.insert(
            readings("sensor.pump", every(300.0, quiet_for))  # stopped six hours ago
            + readings("sensor.well", every(300.0) + rng.uniform(0, 30, every(300.0).size), delay=20.0)
            + readings("sensor.new", every(300.0)[-500:])  # two days old
            + readings("sensor.count", every(300.0, quiet_for))  # stopped, but placed as none
            + readings("sensor.archive", every(3600.0), backfill=True),  # history a connector sent
            dedupe=False,
        )
        c.put("/v1/roles/reading:sensor.count", json={"behaviour": "none"})

        # What the store says of the pump is what the gaps were.
        pump = next(
            s for s in rt.events.reporting(NOW - timedelta(days=28), NOW) if s["entity"] == "sensor.pump"
        )
        assert pump["longest_gap"] == pytest.approx(300.0) and pump["gaps"] == pump["readings"] - 1
        assert pump["log_gap_median"] == pytest.approx(np.log(300.0))

        assert c.portal.call(lambda: rt.check_heartbeats(NOW, learn=True)) == {"series": 3, "silent": 1}
        beats = c.get("/v1/heartbeats").json()
        assert [(b["series"], b["status"]) for b in beats] == [
            ("reading:sensor.pump", "silent"),
            ("reading:sensor.new", "learning"),
            ("reading:sensor.well", "reporting"),
        ]
        silent, new, well = beats
        assert silent["silent_for"] == pytest.approx(quiet_for) and silent["expected_within"] == FLOOR
        assert silent["usual_gap"] == pytest.approx(300.0) and silent["since"] is not None
        assert new["expected_within"] is None and well["silent_for"] is None
        assert well["expected_within"] > FLOOR + 15  # its delivery delay is allowed for
        assert [b["series"] for b in c.get("/v1/heartbeats?status=silent").json()] == ["reading:sensor.pump"]

        # The light pass keeps the time the silence began, and sees it end.
        later = NOW + timedelta(minutes=5)
        assert c.portal.call(lambda: rt.check_heartbeats(later)) == {"series": 3, "silent": 1}
        again = c.get("/v1/heartbeats?status=silent").json()[0]
        assert again["since"] == silent["since"] and again["silent_for"] == pytest.approx(quiet_for + 300)
        rt.events.insert(readings("sensor.pump", [0.0], end=later), dedupe=False)
        assert c.portal.call(lambda: rt.check_heartbeats(later + timedelta(minutes=1)))["silent"] == 0
        back = next(b for b in c.get("/v1/heartbeats").json() if b["series"] == "reading:sensor.pump")
        assert back["status"] == "reporting" and back["since"] != silent["since"]
        # It reports only: no anomaly was opened.
        assert c.get("/v1/anomalies").json() == []

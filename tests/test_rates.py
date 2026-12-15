from datetime import timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.place import false_positive_bound
from horae.rates import THRESHOLD, daily, judge, limit, steps
from test_place import NOW, hourly

HOURS = 28 * 24


def tank(rng, per_day, *, lo=20.0, hi=100.0, last_day=1.0, weekends=1.0, day_spread=0.0, hours=HOURS):
    """A level that runs down at about ``per_day`` a day, with a daily cycle of
    use and hour-to-hour noise, and is put back to ``hi`` when it reaches
    ``lo``. ``last_day`` scales the use in the final day; ``weekends`` the use
    on two days in seven; ``day_spread`` makes whole days busier or quieter."""
    out, v, factor = np.empty(hours), rng.uniform(lo + 10, hi), 1.0
    for i in range(hours):
        if i % 24 == 0:
            factor = rng.lognormal(0, day_spread) if day_spread else 1.0
        use = per_day / 24 * rng.gamma(4, 0.25) * (1 + 0.8 * np.sin(2 * np.pi * i / 24)) * factor
        if (i // 24) % 7 >= 5:
            use *= weekends
        if i >= hours - 24:
            use *= last_day
        v -= use
        if v < lo:
            v = hi
        out[i] = v
    return out


def test_steps_and_days_are_counted_in_the_series_own_direction():
    level = np.array([10.0, 9.0, 8.0, 7.0, 6.0, 5.0, 4.0, 3.0, 10.0, 9.0, np.nan, 7.0])
    moved, resets = steps(level, "drain")
    assert moved[:7].tolist() == [1.0] * 7 and resets.tolist().index(True) == 7 and resets.sum() == 1
    assert (
        np.isnan(moved[7]) and np.isnan(moved[9]) and np.isnan(moved[10])
    )  # a reset and a gap are not movement
    filled, _ = steps(-level, "fill")
    assert filled[:7].tolist() == [1.0] * 7

    # Whole days back from the latest hour; a day short of known hours is unknown,
    # and one with a few missing is scaled up to the full day.
    hours = np.ones(24 * 3 + 5)
    hours[5:20] = np.nan  # most of the first whole day
    hours[30:34] = np.nan  # four hours of the second
    assert np.isnan(daily(hours)[0]) and daily(hours)[1:].tolist() == [24.0, 24.0]
    assert daily(np.ones(10)).size == 0


def test_a_steady_drain_is_recovered_with_its_rate_and_its_time_to_empty():
    level = 500.0 - 0.5 * np.arange(HOURS)  # 12 a day, no noise, never reset
    found = judge(level, "drain", "gal")
    assert found["status"] == "ok" and found["days"] == 26 and found["resets"] == 0
    assert found["rate_usual"] == pytest.approx(12.0) and found["rate_now"] == pytest.approx(12.0)
    assert found["limit"] is None and found["hours_expected"] is None  # nothing says where it ends

    # As a percentage it ends at zero: 80% left at 2.4 a day is 800 hours.
    percent = 400.0 - 0.1 * np.arange(HOURS)
    percent = percent - percent[-1] + 80.0
    found = judge(percent, "drain", "%")
    assert (found["limit"], found["limit_basis"]) == (0.0, "percentage")
    assert found["hours_expected"] == pytest.approx(800.0, rel=0.01)
    assert found["hours_soonest"] == pytest.approx(800.0, rel=0.01) == found["hours_latest"]
    assert judge(100 - percent, "fill", "%")["hours_expected"] == pytest.approx(800.0, rel=0.01)

    assert judge(level[: 5 * 24], "drain", "gal")["status"] == "learning"


def test_the_limit_is_where_it_was_reset_from_unless_the_clock_resets_it():
    rng = np.random.default_rng(4)
    refilled = tank(rng, 9.0)  # refilled at about 20, at whatever hour it gets there
    _, resets = steps(refilled, "drain")
    level, basis = limit(refilled, resets, "drain", "gal")
    assert basis == "resets" and level == pytest.approx(20.0, abs=1.0)

    # A meter that starts again every midnight is heading for nothing.
    meter = np.concatenate([np.cumsum(rng.uniform(0.2, 0.6, 24)) for _ in range(28)])
    _, resets = steps(meter, "fill")
    assert resets.sum() == 27
    assert limit(meter, resets, "fill", "kWh") == (None, "reset by the clock")
    found = judge(meter, "fill", "kWh")
    assert found["status"] == "ok" and found["hours_expected"] is None
    assert found["rate_usual"] == pytest.approx(0.4 * 23, rel=0.15)  # the reset hour is not counted

    # Reset once, or from all over the place: not known.
    once = np.concatenate([100 - np.arange(300.0) * 0.2, 100 - np.arange(372.0) * 0.2])
    assert limit(once, steps(once, "drain")[1], "drain", "gal") == (None, "unknown")


def test_the_time_to_empty_is_right_and_its_band_holds_what_happens():
    """Known answer: on tanks whose days vary by 20%, two to ten days from
    empty, the expected time to the limit is within 25% of what then happens
    at least 85% of the time (measured: 91%, median error 8%), and the band
    from soonest to latest holds it at least 90% of the time (measured: 94%)."""
    rng = np.random.default_rng(20261214)
    close = held = trials = 0
    for _ in range(300):
        per_day = rng.uniform(6.0, 20.0)
        whole = tank(rng, per_day, day_spread=0.2, hours=HOURS + 60 * 24)
        seen, after = whole[:HOURS], whole[HOURS:]
        found = judge(seen, "drain", "gal")
        refill = np.flatnonzero(np.diff(np.concatenate([seen[-1:], after])) > 30)
        if found["hours_expected"] is None or refill.size == 0:
            continue
        actual = float(refill[0] + 1)
        if actual < 48:
            continue  # too near to tell a rate from an hour's noise
        trials += 1
        close += abs(found["hours_expected"] - actual) <= 0.25 * actual
        held += found["hours_soonest"] <= actual <= found["hours_latest"]
    assert trials >= 200
    assert close / trials >= 0.85, close / trials
    assert held / trials >= 0.90, held / trials


def test_a_change_of_rate_is_found_and_an_ordinary_day_is_not():
    """Known answers and the false-positive rate (CLAUDE.md). A day at three
    times the usual use, or with no use at all, is found. Of 4,000 ordinary
    series of four kinds (steady, busy weekends, and days that vary by 20% and
    by 50%) at most 1% may be called fast or slow."""
    rng = np.random.default_rng(20261214)

    def share(status, n=300, **shape):
        return (
            sum(
                judge(tank(rng, rng.uniform(1, 8), **shape), "drain", "gal")["status"] == status
                for _ in range(n)
            )
            / n
        )

    assert share("fast", last_day=3.0) >= 0.98
    assert share("fast", last_day=2.0) >= 0.7  # twice the use is found most of the time
    assert share("slow", last_day=0.0) >= 0.9
    assert share("fast", last_day=3.0, weekends=1.6) >= 0.9

    wrong: dict[str, int] = {}
    trials = 0
    ordinary = {
        "steady": {},
        "busy weekends": {"weekends": 1.6},
        "days vary by 20%": {"day_spread": 0.2},
        "days vary by 50%": {"day_spread": 0.5},
    }
    for name, kind in ordinary.items():
        for _ in range(1000):
            trials += 1
            if judge(tank(rng, rng.uniform(1, 8), **kind), "drain", "gal")["status"] != "ok":
                wrong[name] = wrong.get(name, 0) + 1
    assert false_positive_bound(sum(wrong.values()), trials) <= 0.01, wrong
    assert THRESHOLD == 6.0  # the rates above were measured at this threshold


def test_rates_are_kept_for_drains_and_fills_and_shown(tmp_path):
    rng = np.random.default_rng(6)
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        rt = c.app.state.runtime
        rt.events.insert(
            hourly("sensor.tank", tank(rng, 6.0, last_day=4.0), "gal")
            + hourly("sensor.filter_life", np.linspace(90, 62, HOURS), "%")
            + hourly("sensor.office_temperature", 20 + rng.normal(0, 1, HOURS), "°C"),
            dedupe=False,
        )
        c.portal.call(rt.place, NOW)
        assert c.portal.call(rt.check_rates, NOW) == {"series": 2, "fast": 1}

        rates = c.get("/v1/rates").json()
        assert [r["series"] for r in rates] == ["reading:sensor.tank", "reading:sensor.filter_life"]
        busy, filter_ = rates
        assert (busy["status"], busy["behaviour"], busy["limit_basis"]) == ("fast", "drain", "resets")
        assert busy["rate_now"] > 3 * busy["rate_usual"] and busy["since"] is not None
        assert (filter_["status"], filter_["limit_level"]) == ("ok", 0.0)
        assert filter_["hours_expected"] == pytest.approx(62 / 1.0 * 24, rel=0.02)  # 62% left at 1 a day
        assert [r["series"] for r in c.get("/v1/rates?status=fast").json()] == ["reading:sensor.tank"]

        # The status keeps the time it began, and a series no longer a drain is dropped.
        later = NOW + timedelta(minutes=30)
        c.portal.call(rt.check_rates, later)
        again = c.get("/v1/rates?status=fast").json()[0]
        assert again["since"] == busy["since"] and again["checked_at"] != busy["checked_at"]
        c.put("/v1/roles/reading:sensor.tank", json={"behaviour": "none"})
        assert c.portal.call(rt.check_rates, later) == {"series": 1}
        # It reports only: no anomaly was opened.
        assert c.get("/v1/anomalies").json() == []


def test_a_level_past_the_one_it_was_reset_from_shows_that_was_no_limit():
    # A countdown with two glitches upward near 400, read as resets, that has
    # since run on to 300 without being put back.
    level = 600.0 - 0.45 * np.arange(HOURS)
    level[400:] += 30
    level[450:] += 30
    found = judge(level, "drain", "mi")
    assert found["resets"] == 2 and found["status"] == "ok"
    assert (found["limit"], found["limit_basis"], found["hours_expected"]) == (None, "unknown", None)
    # A percentage at its limit is still there now.
    assert judge(np.maximum(60.0 - 0.5 * np.arange(HOURS), 0.0), "drain", "%")["hours_expected"] == 0.0

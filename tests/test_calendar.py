"""Calendar conditions: the season, the day of the week and the sun as causes."""

import time
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from pydantic import ValidationError

from horae import signals, solar
from horae.access import Access, AccessError
from horae.belief.evaluate import MIN_SWITCHES, Rival, compare, enough_support
from horae.belief.service import Beliefs
from horae.config import Settings
from horae.signals import CalendarSignal
from horae.store import EventStore, MetaStore
from test_belief import ev

BUCKET = 300
NO_LAG = {"lag_min_seconds": 0, "lag_max_seconds": 0}


def noon(day: str) -> int:
    return int(datetime.fromisoformat(f"{day}T12:00:00+00:00").timestamp())


# Where the sun is


def test_day_length_matches_known_values():
    june, december, equinox = noon("2026-06-21"), noon("2026-12-21"), noon("2026-03-20")
    london = solar.day_length(np.array([june, december, equinox]), 51.5)
    assert london[0] == pytest.approx(16.6, abs=0.1)
    assert london[1] == pytest.approx(7.8, abs=0.1)
    assert london[2] == pytest.approx(12.1, abs=0.1)  # a little over 12: refraction and the sun's disc
    assert solar.day_length(np.array([june, december]), 0.0) == pytest.approx([12.1, 12.1], abs=0.1)
    assert solar.day_length(np.array([june, december]), 70.0).tolist() == [24.0, 0.0]
    assert solar.day_length(np.array([june]), -51.5)[0] == pytest.approx(7.8, abs=0.1)


def test_sunrise_and_sunset_in_london():
    start = noon("2026-06-21") - 12 * 3600
    minutes = np.arange(start, start + 86400, 60)
    up = solar.sun_up(minutes, 51.5, -0.13)
    rise = datetime.fromtimestamp(int(minutes[np.argmax(up)]), UTC)
    fall = datetime.fromtimestamp(int(minutes[len(up) - np.argmax(up[::-1])]), UTC)
    # The published times for London on the solstice are 04:43 and 21:21 BST.
    assert abs((rise - datetime(2026, 6, 21, 3, 43, tzinfo=UTC)).total_seconds()) <= 120
    assert abs((fall - datetime(2026, 6, 21, 20, 21, tzinfo=UTC)).total_seconds()) <= 120


# The signal


def ctx(latitude=None, longitude=None):
    return signals.Context(None, None, BUCKET, latitude, longitude)


def buckets(start: datetime, days: int) -> tuple[int, int]:
    lo = int(start.timestamp()) // BUCKET
    return lo, lo + days * 86400 // BUCKET


@pytest.fixture
def utc(monkeypatch):
    """Months, weekdays and hours are local: pin the local zone."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_calendar_fields(utc):
    lo, hi = buckets(datetime(2026, 6, 1, tzinfo=UTC), 7)  # a Monday
    per_day = 86400 // BUCKET

    def held(**fields):
        values, kind = signals.evaluate({"kind": "calendar", **fields}, ctx(51.5, -0.13), lo, hi)
        assert kind == "bool"
        return values

    assert held(weekdays=[0]).sum() == per_day and held(weekdays=[0])[:per_day].all()
    assert held(weekdays=[5, 6])[-2 * per_day :].all()
    assert held(months=[6]).all() and not held(months=[1, 12]).any()
    night = held(hour_from=22, hour_to=6)
    assert night.sum() == 7 * 8 * 3600 // BUCKET and night[0] and not night[per_day // 2]
    assert held(daylight_above=16).all() and not held(daylight_below=16).any()
    up = held(sun="up")
    assert up.sum() * BUCKET / 3600 / 7 == pytest.approx(16.4, abs=0.2)
    # Everything given must hold at once.
    assert held(weekdays=[0], sun="down").sum() == per_day - up[:per_day].sum()


def test_calendar_validation():
    for bad in (
        {},
        {"hour_from": 3},
        {"hour_from": 3, "hour_to": 3},
        {"months": []},
        {"months": [13]},
        {"weekdays": [7]},
        {"daylight_above": 14, "daylight_below": 10},
        {"sun": "sideways"},
    ):
        with pytest.raises(ValidationError):
            CalendarSignal(kind="calendar", **bad)
    with pytest.raises(ValueError, match="HORAE_LATITUDE"):
        signals.check_location({"kind": "calendar", "daylight_above": 12}, ctx())
    with pytest.raises(ValueError, match="HORAE_LONGITUDE"):
        signals.check_location({"kind": "calendar", "sun": "up"}, ctx(51.5))
    signals.check_location({"kind": "calendar", "months": [4]}, ctx())


def test_location_settings():
    settings = Settings.from_env({"HORAE_LATITUDE": "51.5", "HORAE_LONGITUDE": "-0.13"})
    assert (settings.latitude, settings.longitude) == (51.5, -0.13)
    assert Settings.from_env({}).latitude is None
    with pytest.raises(ValueError, match="HORAE_LATITUDE"):
        Settings.from_env({"HORAE_LATITUDE": "91"})


def test_a_site_has_its_own_location(tmp_path):
    path = tmp_path / "access.json"
    path.write_text('{"sites": {"cabin": {"latitude": 60.1, "longitude": 24.9}}}')
    access = Access(Settings(access_file=str(path), latitude=51.5))
    assert access.site_settings["cabin"].latitude == 60.1
    assert access.site_settings["default"].latitude == 51.5
    path.write_text('{"sites": {"cabin": {"latitude": "north"}}}')
    with pytest.raises(AccessError, match="latitude"):
        Access(Settings(access_file=str(path)))


# Testing a calendar cause against history


@pytest.fixture
def stores(tmp_path, utc):
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    yield events, meta
    events.close()
    meta.close()


def test_a_weekly_cause_is_recovered_and_a_season_is_held_back(stores):
    """Birdsong is logged as events. It is louder at weekends (a feeder is filled)
    and louder once days are long (spring). Over one spring, the weekend effect is
    found; the seasonal one shows its posterior but is not called supported,
    because one spring cannot be told apart from any slow trend."""
    events, meta = stores
    rng = np.random.default_rng(11)
    t0 = datetime(2026, 2, 2, tzinfo=UTC)  # a Monday
    days = 112
    hours = np.arange(days * 24)
    t = int(t0.timestamp()) + hours * 3600 + 1800
    weekend = ((t // 86400) + 3) % 7 >= 5
    long_days = solar.day_length(t, 51.5) > 12.5
    rate = 1.0 * np.where(weekend, 2.0, 1.0) * np.where(long_days, 1.8, 1.0)
    rows = [
        ev(t0 + timedelta(hours=int(h), minutes=int(m)), message="tweet", template_id=9)
        for h, n in zip(hours, rng.poisson(rate))
        for m in rng.integers(0, 60, n)
    ]
    events.insert(rows, dedupe=False)
    beliefs = Beliefs(events, meta, BUCKET, 28, latitude=51.5, longitude=-0.13)
    set_id = beliefs.create_set(
        {
            "title": "What makes the birds sing?",
            "effect": {"kind": "series", "series": "template:9"},
            "since": t0,
            "until": t0 + timedelta(days=days),
            "window_seconds": 3600,
            "stratify": "time_of_day",
            "hypotheses": [
                {"title": title, "condition": {"kind": "calendar", **c}, **NO_LAG}
                for title, c in (
                    ("weekends", {"weekdays": [5, 6]}),
                    ("long days", {"daylight_above": 12.5}),
                    ("Wednesdays", {"weekdays": [2]}),
                )
            ],
        }
    )
    evidence = beliefs.evaluate(set_id)
    found = {h["title"]: h for h in beliefs.describe(set_id)["hypotheses"]}
    assert found["weekends"]["status"] == "supported" and found["weekends"]["posterior"] > 0.99
    assert found["Wednesdays"]["status"] != "supported"
    season = evidence["results"][str(found["long days"]["id"])]
    assert found["long days"]["status"] == "testing" and season["switches"] == 1
    assert "slow trend" in season["too_slow"]
    assert found["long days"]["posterior"] > 0.9  # it is shown, not hidden
    assert evidence["mode"] == "observational"


def test_a_daylight_condition_needs_a_location(stores):
    events, meta = stores
    beliefs = Beliefs(events, meta, BUCKET, 28)
    set_id = beliefs.create_set(
        {
            "title": "t",
            "effect": {"kind": "series", "series": "template:9"},
            "window_seconds": 3600,
            "stratify": "time_of_day",
        }
    )
    spec = {"title": "spring", "lag_min_seconds": 0, "lag_max_seconds": 0}
    with pytest.raises(ValueError, match="HORAE_LATITUDE"):
        beliefs.add_hypothesis(set_id, {**spec, "condition": {"kind": "calendar", "daylight_above": 12}})
    beliefs.add_hypothesis(set_id, {**spec, "condition": {"kind": "calendar", "months": [3, 4, 5]}})


# How often a condition with no effect is called supported


def _false_positive_rate(switch_every_days: int, drift: float, runs: int, days: int = 240) -> float:
    """The share of runs in which a condition with no effect at all is called
    supported, when the effect drifts slowly for reasons of its own."""
    n = days * 24
    day = np.arange(n) // 24
    condition = (day // switch_every_days) % 2 == 1
    strata, cells, phase = (np.arange(n) % 24) // 6, np.arange(n) // 6, np.arange(n) % 24
    hits = 0
    for seed in range(runs):
        rng = np.random.default_rng(seed)
        level = np.cumsum(rng.normal(0, drift, days))
        y = rng.poisson(2.0 * np.exp(np.repeat(level - level.mean(), 24)))
        rivals = [
            Rival(0, "null"),
            Rival(1, "catch_all"),
            Rival(2, "cause", condition=condition, min_switches=MIN_SWITCHES),
        ]
        results, facts = compare(y.astype(float), "count", rivals, strata, cells, phase)
        hits += results[2].posterior >= 0.9 and enough_support(results[2], facts["windows"])
    return hits / runs


@pytest.mark.parametrize("drift", [0.03, 0.1])
@pytest.mark.parametrize("switch_every_days", [240, 60, 15, 10, 7])
def test_false_positive_rate_under_drift(switch_every_days, drift):
    """A slow condition is held back; one that switches often enough to be judged
    is called supported in at most 5% of runs where it does nothing.

    Without the hold, a condition switching once in 240 days was called
    supported in 69% of runs at the smaller drift and 44% at the larger."""
    rate = _false_positive_rate(switch_every_days, drift, runs=100)
    assert rate <= 0.05, rate


# A site's own time zone


def test_a_site_reckons_days_in_its_own_zone():
    from horae.objectives import period_end, period_start
    from horae.series import local_times, zone

    auckland = zone("Pacific/Auckland")
    assert zone("") is None
    with pytest.raises(ValueError, match="IANA"):
        zone("Mars/Olympus")
    # Monday 1 June 2026 at 00:00 UTC is already Monday noon in Auckland (UTC+12)...
    lo = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp()) // BUCKET
    values, _ = signals.evaluate(
        {"kind": "calendar", "weekdays": [0]},
        signals.Context(None, None, BUCKET, zone=auckland),
        lo - 12 * 12,
        lo + 12 * 12,
    )
    # ...so the twelve hours before it are Monday morning there, and the twelve after, Monday afternoon.
    assert values.all()
    # Daylight saving: London is UTC+1 in June and UTC+0 in December.
    london = zone("Europe/London")
    june = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp()) // 3600
    december = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp()) // 3600
    assert local_times(june, june + 1, 3600, london)[0] - june * 3600 == 3600
    assert local_times(december, december + 1, 3600, london)[0] - december * 3600 == 0
    # An objective's day starts at local midnight, even across a clock change.
    now = datetime(2026, 3, 29, 12, tzinfo=UTC)  # the day the clocks go forward in London
    assert period_start("day", now, london) == datetime(2026, 3, 29, 0, tzinfo=UTC)
    assert period_end("day", now, london) == datetime(2026, 3, 29, 23, tzinfo=UTC)


def test_time_zone_settings(tmp_path):
    assert Settings.from_env({"HORAE_TIMEZONE": "Europe/Paris"}).timezone == "Europe/Paris"
    with pytest.raises(ValueError, match="IANA"):
        Settings.from_env({"HORAE_TIMEZONE": "Paris"})
    path = tmp_path / "access.json"
    path.write_text('{"sites": {"cabin": {"timezone": "Atlantis/Lost"}}}')
    with pytest.raises(AccessError, match="cabin"):
        Access(Settings(access_file=str(path)))

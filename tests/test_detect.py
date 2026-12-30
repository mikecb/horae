import time
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.detect import DetectConfig, Detector, RunTracker, _resolution, forecast_origin
from horae.forecast import FallbackForecaster, RemoteForecaster, SeasonalBaseline
from horae.replay import Injection, run_replay
from horae.series import Frame, load_frame, local_times
from horae.store import EventStore, MetaStore
from horae.store.events import EventRow
from horae.worker.app import create_worker_app

BUCKET = 300
T0 = datetime(2026, 11, 1, tzinfo=UTC)
DAYS = 10
NOW = T0 + timedelta(days=DAYS)


def row(t, entity=None, value=None, message=None, template_id=None):
    return EventRow(
        time=t,
        received=t,
        source="test",
        entity=entity,
        kind="reading" if value is not None else "log",
        value=value,
        state=None,
        unit=None,
        message=message,
        severity=None,
        template_id=template_id,
        attributes={},
        backfill=False,
        resolution=None,
    )


def temperature(n, seed=0, start=0):
    """A daily cycle with noise, one reading per bucket."""
    rng = np.random.default_rng(seed)
    i = np.arange(start, start + n)
    return 21 + 2 * np.sin(2 * np.pi * i / 288) + rng.normal(0, 0.1, n)


@pytest.fixture
def stores(tmp_path):
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    yield events, meta
    events.close()
    meta.close()


def fill(events, entities=("sensor.a", "sensor.b"), days=DAYS):
    n = days * 288
    for k, entity in enumerate(entities):
        values = temperature(n, seed=k)
        events.insert(
            [row(T0 + timedelta(seconds=BUCKET * i + 10), entity, float(v)) for i, v in enumerate(values)],
            dedupe=False,
        )


def add(events, entity, start_bucket, values):
    events.insert(
        [
            row(T0 + timedelta(seconds=BUCKET * (start_bucket + i) + 10), entity, float(v))
            for i, v in enumerate(values)
        ],
        dedupe=False,
    )


CFG = DetectConfig(bucket=BUCKET)


def test_frame_buckets_and_fills(stores):
    events, _ = stores
    events.insert(
        [
            row(T0 + timedelta(minutes=1), "s", 1.0),
            row(T0 + timedelta(minutes=2), "s", 3.0),
            row(T0 + timedelta(minutes=21), "s", 5.0),
            row(T0 + timedelta(minutes=6), None, message="x", template_id=7),
        ],
        dedupe=False,
    )
    b0 = int(T0.timestamp()) // BUCKET
    frame = load_frame(events, b0, b0 + 6, BUCKET, min_template_events=1)
    assert frame.ids == ["reading:s", "template:7"]
    # Readings are averaged per bucket and carried forward; counts default to zero.
    assert frame.values[0].tolist() == [2.0, 2.0, 2.0, 2.0, 5.0, 5.0]
    assert frame.values[1].tolist() == [0, 1, 0, 0, 0, 0]
    assert frame.is_count.tolist() == [False, True]


def test_baseline_follows_daily_cycle():
    n, horizon = 7 * 288, 12
    y = temperature(n + horizon, seed=1)
    b0 = int(T0.timestamp()) // BUCKET
    fc = SeasonalBaseline().forecast(y[None, :n], local_times(b0, b0 + n + horizon, BUCKET), horizon, BUCKET)
    assert fc.median.shape == (1, horizon)
    assert np.abs(fc.median[0] - y[n:]).max() < 0.6
    assert 0.05 < fc.scale[0, 0] < 0.5
    assert (fc.q10 < fc.median).all() and (fc.median < fc.q90).all()


def test_baseline_handles_gaps_and_flat_series():
    n = 3 * 288
    y = np.vstack([temperature(n), np.full(n, 5.0)])
    y[0, 100:400] = np.nan
    b0 = int(T0.timestamp()) // BUCKET
    fc = SeasonalBaseline().forecast(y, local_times(b0, b0 + n + 12, BUCKET), 12, BUCKET)
    assert np.isfinite(fc.median).all() and np.isfinite(fc.scale).all()
    assert np.allclose(fc.median[1], 5.0) and np.allclose(fc.scale[1], 0.0)


def test_run_tracker_opens_and_closes():
    tracker = RunTracker(DetectConfig(min_buckets=3, gap=2, threshold=4))
    feed = lambda b, z: tracker.feed("s", b, z, 1.0, 0.0, "m")
    assert feed(0, 9) is None and feed(1, 9) is None
    assert feed(2, 1) is None  # broken before it became an anomaly
    assert feed(3, 5) is None and feed(4, -12) is None
    change, run = feed(5, 6)
    assert change == "open" and run.start == 3 and run.peak_z == -12
    assert feed(6, 0) is None and feed(7, 0) is None  # within the allowed gap
    assert feed(8, 7)[0] == "update"
    assert feed(9, 0) is None and feed(10, float("nan")) is None
    change, run = feed(11, 0)
    assert change == "close" and run.last == 8
    assert tracker.runs == {}


def test_live_detection_opens_and_closes_an_anomaly(stores):
    events, meta = stores
    fill(events)
    detector = Detector(events, meta, SeasonalBaseline(), CFG)
    end = DAYS * 288
    at = lambda bucket: T0 + timedelta(seconds=BUCKET * bucket + 90)

    assert detector.tick(at(end)) == 1  # first run scores only the newest bucket
    assert detector.tick(at(end)) == 0
    assert meta.list_anomalies() == []

    # sensor.a jumps by three degrees; sensor.b carries on as usual.
    add(events, "sensor.a", end, temperature(6, start=end) + 3)
    add(events, "sensor.b", end, temperature(6, seed=1, start=end))
    for b in range(end + 1, end + 7):
        detector.tick(at(b))
    (anomaly,) = meta.list_anomalies()
    assert anomaly["series"] == "reading:sensor.a" and anomaly["entity"] == "sensor.a"
    assert anomaly["status"] == "open" and anomaly["direction"] == "high"
    assert anomaly["start_time"] == (T0 + timedelta(seconds=BUCKET * end)).isoformat()
    assert anomaly["peak_score"] > 10 and anomaly["model"] == "baseline"
    assert 2.5 < anomaly["peak_observed"] - anomaly["peak_expected"] < 3.5

    # A restart picks the open anomaly up, and it closes once readings return.
    detector = Detector(events, meta, SeasonalBaseline(), CFG)
    add(events, "sensor.a", end + 6, temperature(6, start=end + 6))
    for b in range(end + 7, end + 13):
        detector.tick(at(b))
    (closed,) = meta.list_anomalies()
    assert closed["id"] == anomaly["id"] and closed["status"] == "closed"
    assert closed["end_time"] == (T0 + timedelta(seconds=BUCKET * (end + 6))).isoformat()


def test_log_burst_is_detected(stores):
    events, meta = stores
    rng = np.random.default_rng(3)
    lines = []
    for b in range(DAYS * 288):  # a template that normally fires about once per bucket
        lines += [
            row(T0 + timedelta(seconds=BUCKET * b + 5 + j), message="m", template_id=1)
            for j in range(rng.poisson(1.0))
        ]
    end = DAYS * 288
    for b in range(end, end + 5):
        lines += [row(T0 + timedelta(seconds=BUCKET * b + j), message="m", template_id=1) for j in range(40)]
    events.insert(lines, dedupe=False)
    detector = Detector(events, meta, SeasonalBaseline(), CFG)
    detector.tick(T0 + timedelta(seconds=BUCKET * end + 90))
    for b in range(end + 1, end + 6):
        detector.tick(T0 + timedelta(seconds=BUCKET * b + 90))
    (anomaly,) = meta.list_anomalies()
    assert anomaly["series"] == "template:1" and anomaly["template_id"] == 1
    assert anomaly["direction"] == "high" and anomaly["entity"] is None


def test_long_gap_starts_afresh(stores):
    events, meta = stores
    fill(events)
    detector = Detector(events, meta, SeasonalBaseline(), CFG)
    end = DAYS * 288
    detector.tick(T0 + timedelta(seconds=BUCKET * end + 90))
    add(events, "sensor.a", end, temperature(4, start=end) + 3)
    for b in range(end + 1, end + 5):
        detector.tick(T0 + timedelta(seconds=BUCKET * b + 90))
    assert meta.list_anomalies()[0]["status"] == "open"
    # Two days later, with nothing scored in between, the open anomaly is closed.
    assert detector.tick(T0 + timedelta(days=DAYS + 2)) == 1
    assert meta.list_anomalies()[0]["status"] == "closed"


def test_replay_finds_injected_faults(stores):
    events, meta = stores
    fill(events, entities=("sensor.a", "sensor.b", "sensor.c"))
    report = run_replay(
        events,
        meta,
        SeasonalBaseline(),
        CFG,
        since=T0 + timedelta(days=4),
        until=NOW,
        inject=Injection(per_series=4, magnitude=1.0, duration=12, seed=1),
    )
    # The shift is one standard deviation of the daily cycle, ~14x the noise.
    inj = report["injection"]
    assert report["series_scored"] == 3 and report["models"] == ["baseline"]
    assert inj["faults"] >= 9
    assert inj["recall"] >= 0.9
    assert inj["median_delay_seconds"] == 3 * BUCKET
    assert inj["other_anomalies"] <= 2
    assert meta.list_anomalies(origin="replay") == []

    clean = run_replay(events, meta, SeasonalBaseline(), CFG, since=T0 + timedelta(days=4), until=NOW)
    assert clean["anomalies"] <= 1


def test_replay_matches_live_and_records(stores):
    events, meta = stores
    fill(events)
    end = DAYS * 288
    add(events, "sensor.a", end, temperature(8, start=end) + 3)
    add(events, "sensor.b", end, temperature(8, seed=1, start=end))
    kwargs = dict(since=NOW - timedelta(hours=2), until=NOW + timedelta(minutes=40), record=True)
    report = run_replay(events, meta, SeasonalBaseline(), CFG, series="reading:sensor.*", **kwargs)
    assert report["recorded"] and report["anomalies"] == 1
    run_replay(events, meta, SeasonalBaseline(), CFG, **kwargs)  # recording again replaces
    (a,) = meta.list_anomalies(origin="replay")
    assert a["series"] == "reading:sensor.a" and a["status"] == "open"
    assert a["start_time"] == NOW.isoformat()
    with pytest.raises(ValueError):
        run_replay(events, meta, SeasonalBaseline(), CFG, inject=Injection(), **kwargs)


class FakeBackend:
    name = "fake-model"
    max_horizon = 64

    def forecast(self, histories, horizon):
        last = np.array([h[-1] for h in histories])[:, None] * np.ones((1, horizon))
        return last, last - 1, last + 1


def test_remote_forecaster_and_fallback():
    with TestClient(
        create_worker_app(FakeBackend(), token="w"), headers={"Authorization": "Bearer w"}
    ) as http:
        remote = RemoteForecaster("http://testserver", context=50)
        remote._client = http
        y = np.vstack([temperature(100), temperature(100, seed=2)])
        y[0, :5] = np.nan
        y[1, 60:70] = np.nan
        fc = remote.forecast(y, np.arange(112), 12, BUCKET)
        assert fc.model == "fake-model" and fc.median.shape == (2, 12)
        assert np.allclose(fc.median[:, 0], y[:, -1])
        assert np.allclose(fc.scale, 2 / 2.5631)
        assert remote.health()["model"] == "fake-model"

        assert http.post("/v1/forecast", json={"histories": [[1.0] * 5], "horizon": 3}).status_code == 422
        assert http.post("/v1/forecast", json={"histories": [[1.0] * 40], "horizon": 999}).status_code == 422
        assert http.get("/v1/health", headers={"Authorization": "Bearer no"}).status_code == 401

    down = RemoteForecaster("http://127.0.0.1:9", timeout=0.5)
    both = FallbackForecaster(down, SeasonalBaseline())
    fc = both.forecast(y, local_times(0, 112, BUCKET), 12, BUCKET)
    assert fc.model == "baseline" and both.last_error


def test_series_anomaly_and_replay_api(tmp_path):
    now = datetime.now(UTC).replace(microsecond=0)
    start = now - timedelta(days=4)
    n = 4 * 288
    values = temperature(n)
    values[-150:-138] += 3
    events = [
        {
            "time": (start + timedelta(seconds=BUCKET * i)).isoformat(),
            "source": "test",
            "entity": "sensor.a",
            "value": float(v),
        }
        for i, v in enumerate(values)
    ]
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        assert c.post("/v1/backfill", json={"events": events}).json()["stored"] == n

        (info,) = c.get("/v1/series").json()
        assert info["id"] == "reading:sensor.a" and info["events"] == n
        data = c.get("/v1/series/reading:sensor.a").json()
        assert data["bucket_seconds"] == BUCKET and 287 <= len(data["points"]) <= 289
        assert c.get("/v1/series/reading:nope").status_code == 404

        body = {"since": (now - timedelta(days=2)).isoformat(), "until": now.isoformat(), "record": True}
        job = c.post("/v1/replays", json=body)
        assert job.status_code == 202
        job = job.json()
        deadline = time.time() + 30
        while job["status"] == "running" and time.time() < deadline:
            time.sleep(0.1)
            job = c.get(f"/v1/replays/{job['id']}").json()
        assert job["status"] == "done", job
        assert job["report"]["anomalies"] == 1 and job["report"]["recorded"]

        assert c.get("/v1/anomalies").json() == []  # live only, by default
        (a,) = c.get("/v1/anomalies", params={"origin": "replay"}).json()
        assert a["entity"] == "sensor.a" and a["direction"] == "high" and a["status"] == "closed"
        assert c.get(f"/v1/anomalies/{a['id']}").json()["series"] == "reading:sensor.a"
        assert c.get("/v1/anomalies/999").status_code == 404
        assert c.get("/v1/anomalies", params={"since": now.isoformat()}).json() == []

        bad = {**body, "inject": {}}
        assert c.post("/v1/replays", json=bad).status_code == 422
        assert (
            c.post("/v1/replays", json={**body, "record": False, "forecaster": "timesfm"}).status_code == 422
        )
        health = c.get("/v1/health").json()["detection"]
        assert health["enabled"] is False and health["forecast_server"] == {"configured": False}


def test_a_series_that_switches_between_levels_is_not_an_anomaly():
    """A fridge's compressor or an appliance coming on moves power between two
    levels many times a day. That is its normal behaviour. A new level is not."""
    bucket, horizon, per_day = 300, 12, 288
    start = 1764547200  # a Monday, 00:00 UTC

    def fridge(rng, n):
        t = np.arange(n)
        return np.where((t % 12) < 4, 150.0, 5.0) + rng.normal(0, 3, n)

    def appliance(rng, n):
        on = rng.random(n) < 0.15
        return np.convolve(80 + np.where(on, 1200.0, 0.0) + rng.normal(0, 15, n), np.ones(3) / 3, "same")

    def alarmed(y, history):
        times = start + np.arange(history + horizon) * bucket
        fc = SeasonalBaseline().forecast(y[None, :history], times, horizon, bucket)
        scale = np.maximum(fc.scale, _resolution(y[:history]))
        z = (y[history : history + horizon] - fc.median[0]) / scale[0]
        return int((np.abs(z) >= 4).sum()) >= 3

    rng = np.random.default_rng(0)
    for make in (fridge, appliance):
        for days in (1, 3, 7, 14):
            history = days * per_day
            trials = [make(rng, history + horizon) for _ in range(30)]
            # False alarms: none, whatever the history.
            assert sum(alarmed(y, history) for y in trials) == 0, (make.__name__, days)
            # Known answer: a level it has never been at is still found.
            for y in trials[:10]:
                y[history:] += 2500
            assert all(alarmed(y, history) for y in trials[:10]), (make.__name__, days)


class Overconfident:
    """A learned forecaster as it behaves on a series that switches between
    levels: it predicts the level the series is on, with an interval as narrow
    as the noise within that level."""

    name = "overconfident-model"

    def forecast(self, histories, times, horizon, bucket):
        from horae.forecast.base import DECILE_SPAN, Forecast

        recent = histories[:, -6:]
        level = np.nanmedian(recent, axis=1, keepdims=True) * np.ones((1, horizon))
        noise = np.nanmedian(np.abs(np.diff(recent, axis=1)), axis=1, keepdims=True) + 1e-6
        half = 0.5 * DECILE_SPAN * noise * np.ones((1, horizon))
        return Forecast(level, level - half, level + half, self.name)


def _alarmed(y, history, forecaster, horizon=12):
    """Whether the horizon after ``history`` would open an anomaly."""
    b0 = 1764547200 // BUCKET  # a Monday, 00:00 UTC
    frame = Frame(
        b0,
        BUCKET,
        ["reading:sensor.x"],
        y[None, : history + horizon].copy(),
        np.array([False]),
        np.array([0]),
    )
    fc = forecast_origin(frame, b0 + history, forecaster, DetectConfig(bucket=BUCKET, horizon=horizon))
    z = (y[history : history + horizon] - fc.median[0, :horizon]) / fc.scale[0, :horizon]
    return int((np.abs(z) >= 4).sum()) >= 3


def test_a_learned_forecast_is_widened_for_a_series_that_switches_between_levels():
    """A learned model's interval is narrow at whichever level a series is on,
    so without this every switch would be an anomaly. A new level still is."""
    horizon, per_day = 12, 288

    def fridge(rng, n):
        t = np.arange(n)
        return np.where((t % 12) < 4, 150.0, 5.0) + rng.normal(0, 3, n)

    def appliance(rng, n):
        on = rng.random(n) < 0.15
        return np.convolve(80 + np.where(on, 1200.0, 0.0) + rng.normal(0, 15, n), np.ones(3) / 3, "same")

    rng = np.random.default_rng(0)
    for make in (fridge, appliance):
        for days in (1, 3, 7, 14):
            history = days * per_day
            trials = [make(rng, history + horizon) for _ in range(30)]
            # False alarms: none, whatever the history.
            assert sum(_alarmed(y, history, Overconfident()) for y in trials) == 0, (make.__name__, days)
            # Known answer: a level it has never been at is still found.
            for y in trials[:10]:
                y[history:] += 2500
            assert all(_alarmed(y, history, Overconfident()) for y in trials[:10]), (make.__name__, days)


def test_a_learned_forecast_keeps_its_sensitivity_on_a_steady_series():
    """The widening is only for series whose past errors are heavy-tailed. On a
    daily cycle with normal noise it adds nothing, so a learned model that
    forecasts well still finds a shift the baseline's wider spread would miss."""
    from horae.forecast.base import DECILE_SPAN, Forecast

    horizon, history = 12, 7 * 288
    b0 = 1764547200 // BUCKET
    times = local_times(b0, b0 + history + horizon, BUCKET)

    class Good:
        """Knows the cycle exactly; its interval is the noise."""

        name = "good-model"

        def forecast(self, histories, times, horizon, bucket):
            i = np.arange(history, history + horizon)
            median = np.tile(21 + 2 * np.sin(2 * np.pi * i / 288), (len(histories), 1))
            half = 0.5 * DECILE_SPAN * 0.1
            return Forecast(median, median - half, median + half, self.name)

    ys = np.vstack([temperature(history + horizon, seed=s) for s in range(100)])
    spread = SeasonalBaseline().switching_spread(ys[:, :history], times, horizon, BUCKET)
    assert (spread == 0).all()  # never widened: no false trigger in 100 series
    assert sum(_alarmed(y, history, Good()) for y in ys) <= 1  # false alarms stay rare
    shifted = ys[:20].copy()
    shifted[:, history:] += 0.6  # six of its own standard deviations
    assert all(_alarmed(y, history, Good()) for y in shifted)


class Flaky:
    """Fails the first ``failures`` posts, then forwards to ``client``."""

    def __init__(self, client, failures, error):
        self.client, self.failures, self.error, self.posts = client, failures, error, []

    def post(self, url, json):
        self.posts.append(len(json["histories"]))
        if len(self.posts) <= self.failures:
            raise self.error
        return self.client.post(url, json=json)


def test_remote_forecaster_sends_batches_and_tries_again():
    import httpx

    with TestClient(
        create_worker_app(FakeBackend(), token="w"), headers={"Authorization": "Bearer w"}
    ) as http:
        y = np.vstack([temperature(100, seed=s) for s in range(7)])
        remote = RemoteForecaster("http://testserver", context=50, batch=3)
        remote._client = Flaky(http, 0, None)
        fc = remote.forecast(y, np.arange(112), 12, BUCKET)
        assert remote._client.posts == [3, 3, 1]  # however many series, a request stays small
        assert fc.median.shape == (7, 12) and np.allclose(fc.median[:, 0], y[:, -1])

        remote._client = Flaky(http, 1, httpx.ReadTimeout("timed out"))
        assert remote.forecast(y, np.arange(112), 12, BUCKET).median.shape == (7, 12)
        assert remote._client.posts == [3, 3, 3, 1]  # the timed-out batch was sent again

        remote._client = Flaky(http, 2, httpx.ReadTimeout("timed out"))
        with pytest.raises(httpx.ReadTimeout):  # once more, not forever
            remote.forecast(y, np.arange(112), 12, BUCKET)


def test_health_says_when_detection_has_fallen_back(tmp_path):
    with TestClient(
        create_app(make_settings(tmp_path, forecast_url="http://127.0.0.1:9")), headers=AUTH
    ) as c:
        server = c.get("/v1/health").json()["detection"]["forecast_server"]
        assert server["configured"] and server["in_use"] is None  # nothing forecast yet

        rt = c.app.state.runtime
        rt.remote._client = httpx_client_that_times_out()
        y = np.vstack([temperature(400)])
        fc = rt.forecaster.forecast(y, local_times(0, 412, BUCKET), 12, BUCKET)
        assert fc.model == "baseline"

        server = c.get("/v1/health").json()["detection"]["forecast_server"]
        assert server["in_use"] is False and "ReadTimeout" in server["last_error"]
        assert server["last_failure"] and server["retry_at"] > server["last_failure"]


def httpx_client_that_times_out():
    import httpx

    def handler(request):
        raise httpx.ReadTimeout("timed out", request=request)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_worker_runs_series_through_timesfm_together(monkeypatch):
    """The forecast server runs series through TimesFM 3 in batches and reads
    the median and the 10th and 90th percentiles from its quantiles. Run one
    at a time, a forecast of six hundred series took over a minute and a half
    on a large GPU."""
    import sys
    import types

    loaded, asked = {}, {}

    class Forecaster:
        config = types.SimpleNamespace(quantiles=[0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9])

        @classmethod
        def from_pretrained(cls, repo, **kwargs):
            loaded.update(repo=repo, **kwargs)
            return cls()

        def predict_batch(self, contexts, horizon, **kwargs):
            asked.update(contexts=contexts, **kwargs)
            for c in contexts:
                # Quantile q of each step is the last value plus 10 q.
                q = np.array(self.config.quantiles)
                yield types.SimpleNamespace(quantiles=c[-1] + 10 * q * np.ones((horizon, 1)))

    fake = types.SimpleNamespace(TimesFM3Forecaster=Forecaster)
    torch = types.SimpleNamespace(
        set_float32_matmul_precision=lambda p: None, cuda=types.SimpleNamespace(is_available=lambda: False)
    )
    monkeypatch.setitem(sys.modules, "timesfm3", fake)
    monkeypatch.setitem(sys.modules, "torch", torch)
    from horae.worker.app import TimesFM

    model = TimesFM()
    assert model.batch == 128 and loaded["per_core_batch_size"] == 128
    assert loaded["repo"] == "google/timesfm-3.0-pytorch" and model.name == "timesfm-3.0-pytorch"
    TimesFM(batch=32)
    assert loaded["per_core_batch_size"] == 32

    histories = [np.arange(40.0), np.arange(20000.0)]
    median, q10, q90 = model.forecast(histories, 12)
    assert median.shape == q10.shape == q90.shape == (2, 12)
    assert np.allclose(median[:, 0], [39 + 5, 19999 + 5])
    assert np.allclose(q10[:, 0], [39 + 1, 19999 + 1]) and np.allclose(q90[:, 0], [39 + 9, 19999 + 9])
    assert len(asked["contexts"][1]) == 15360  # history beyond the model's context is dropped
    assert asked["return_quantiles"] and asked["make_positive"]

    monkeypatch.setenv("HORAE_WORKER_BATCH", "64")
    monkeypatch.setenv("HORAE_WORKER_TOKEN", "w")
    with TestClient(create_worker_app(), headers={"Authorization": "Bearer w"}) as http:
        assert http.get("/v1/health").json()["batch"] == 64
        body = {"histories": [[float(i) for i in range(40)]], "horizon": 3}
        assert http.post("/v1/forecast", json=body).json()["median"] == [[44.0, 44.0, 44.0]]


class Follower:
    """A learned forecaster as it behaves after a change of level: it expects
    the level of the last two buckets, with an interval as wide as the noise."""

    name = "follower-model"

    def forecast(self, histories, times, horizon, bucket):
        from horae.forecast.base import DECILE_SPAN, Forecast

        level = histories[:, -2:].mean(axis=1, keepdims=True) * np.ones((1, horizon))
        step = np.diff(histories, axis=1)
        centre = np.nanmedian(step, axis=1, keepdims=True)
        sigma = 1.4826 * np.nanmedian(np.abs(step - centre), axis=1, keepdims=True) / np.sqrt(2)
        half = 0.5 * DECILE_SPAN * np.sqrt(1.5) * sigma * np.ones((1, horizon))
        return Forecast(level, level - half, level + half, self.name)


def _opened(values, cfg, lo, hi, carry=True):
    """The (row, bucket) at which each anomaly starts when [lo, hi) is scored
    as live detection scores it. Without ``carry`` each forecast judges alone."""
    from horae.detect import feed, score

    b0 = 1764547200 // BUCKET  # a Monday, 00:00 UTC, and the start of an hour
    ids = [f"reading:sensor.s{i}" for i in range(len(values))]
    frame = Frame(b0, BUCKET, ids, values, np.zeros(len(values), bool), np.zeros(len(values), int))
    tracker, previous, out = RunTracker(cfg), None, []
    for origin in range(b0 + lo - lo % cfg.horizon, b0 + hi, cfg.horizon):
        forecast = forecast_origin(frame, origin, Follower(), cfg)
        for b, z, observed, expected in score(frame, forecast, b0 + lo, b0 + hi):
            changes = feed(tracker, frame, forecast, previous if carry else None, b, z, observed, expected)
            out += [(ids.index(run.series), run.start - b0) for change, run in changes if change == "open"]
        previous = forecast
    return out


def test_a_shift_just_before_a_new_forecast_is_still_found():
    """A forecast made from history that already holds a shift's first buckets
    follows it, so a shift beginning in the last two buckets of an hour used
    to be called ordinary by the next forecast before it had run for three.
    Measured here: found in 28 of 80 series without the carry-over, 80 of 80
    with it, and every other position in the hour is unchanged."""
    cfg, history, series = DetectConfig(bucket=BUCKET), 2 * 288, 40
    rng = np.random.default_rng(0)
    found = {True: {}, False: {}}
    for carry in (True, False):
        for position in range(cfg.horizon):
            values = rng.normal(20, 0.1, (series, history + 48))
            start = history + position
            values[:, start : start + 12] += 1.0  # ten standard deviations
            opened = _opened(values, cfg, history, history + 36, carry)
            found[carry][position] = len({row for row, at in opened if start <= at < start + 12})
    assert all(n == series for n in found[True].values())
    assert all(found[False][position] == series for position in range(10))
    assert found[False][10] + found[False][11] < series  # the blind spot this closes


def test_the_carry_over_raises_no_more_false_alarms():
    """False-positive rate, on 300 series of plain noise over 7 days. At the
    threshold in use (4) there are none either way. At 2, where noise alone
    opens anomalies, the rate is 0.193 per series-day with the carry-over and
    0.198 without: a run is judged by one forecast, not given a second chance."""
    history, days = 2 * 288, 7
    values = np.random.default_rng(1).normal(20, 0.1, (300, history + days * 288))
    hi = values.shape[1]
    assert _opened(values.copy(), DetectConfig(bucket=BUCKET), history, hi) == []
    loose = DetectConfig(bucket=BUCKET, threshold=2.0)
    with_carry = len(_opened(values.copy(), loose, history, hi))
    without = len(_opened(values.copy(), loose, history, hi, carry=False))
    assert 0 < with_carry <= without
    assert with_carry / (300 * days) < 0.25


def test_injected_faults_go_only_where_detection_can_see_them(stores):
    events, meta = stores
    n = DAYS * 288
    fill(events, entities=("sensor.a",))
    # Reports for four days, is silent for five, and comes back for the last.
    gappy = temperature(n, seed=1)
    add(events, "sensor.gappy", 0, gappy[: 4 * 288])
    add(events, "sensor.gappy", 9 * 288, gappy[9 * 288 :])
    # Appears half a day before the end: not scored until it has a day of history.
    add(events, "sensor.young", n - 144, temperature(144, seed=2))
    add(events, "sensor.flat", 0, np.full(n, 5.0))
    # A log line seen a few times a day: most buckets hold none.
    rng = np.random.default_rng(3)
    lines = [
        row(T0 + timedelta(seconds=BUCKET * int(b) + 5), message="m", template_id=1)
        for b in rng.choice(n, 60, replace=False)
    ]
    events.insert(lines, dedupe=False)

    report = run_replay(
        events,
        meta,
        SeasonalBaseline(),
        CFG,
        since=T0 + timedelta(days=4),
        until=NOW,
        inject=Injection(per_series=3, magnitude=5.0, duration=12, seed=0),
    )
    inj, faults = report["injection"], report["fault_list"]
    assert inj["faults"] == len(faults)
    assert inj["series_without_faults"] == {"flat": 1, "nowhere_to_put_one": 1}
    by_series: dict[str, list] = {}
    for f in faults:
        by_series.setdefault(f["series"], []).append(f)
    assert "reading:sensor.flat" not in by_series and "reading:sensor.young" not in by_series
    # No fault falls in the silence, past the six hours a reading is carried forward.
    silent_from = T0 + timedelta(days=4, hours=6)
    for f in by_series["reading:sensor.gappy"]:
        start = datetime.fromisoformat(f["start_time"])
        assert not silent_from - timedelta(hours=1) <= start < T0 + timedelta(days=9)
    # A count that is mostly zero gets a burst the Poisson floor cannot hide.
    assert all(f["shift"] == 5.0 for f in by_series["template:1"])
    assert inj["by_kind"]["count"]["recall"] == 1.0
    assert inj["by_kind"]["reading"]["faults"] + inj["by_kind"]["count"]["faults"] == inj["faults"]
    assert inj["recall"] >= 0.9
    assert {"bucket_of_hour", "detected", "delay_seconds"} <= set(faults[0])

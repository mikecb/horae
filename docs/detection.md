# Detection

How Horae turns events into series, flags anomalies, and how to check that on your own history. Back to the [README](../README.md).

## How it works

Events become series: `reading:<entity>` is the mean reading per bucket, and
`template:<id>` is the count of matching log lines per bucket. Once a series has a
day of history, each completed bucket is scored against a forecast made from earlier
data only. Three consecutive buckets more than four forecast standard deviations out
open an anomaly; it closes once the series is back inside for more than two buckets.

Things to know:

- Forecasts are made once an hour for the hour ahead, so TimesFM is asked about once
  an hour for every series, in requests of `HORAE_FORECAST_BATCH` series each.
- A reading that moves between levels as part of its normal behaviour, such as power
  when a fridge's compressor cycles, is judged against the spread of all its past
  errors, so a switch to a level it has been at before is not an anomaly. A level it
  has never reached still is. This holds whichever forecaster is used: TimesFM's own
  interval is narrow at whichever level such a series is on, so for a series that
  often jumps by far more than its usual change, it is widened to the baseline's.
- Each forecast is made a little past its hour, and an excursion that has begun but
  not yet run for three buckets when the next forecast takes over is judged to its
  opening by the forecast it began under. The next one is made from history that
  already holds the excursion's first buckets, so a forecaster that follows the
  recent level would call the rest ordinary, and a shift beginning in the last two
  buckets of an hour would go unseen.
- A persistent shift is absorbed into the baseline's expectation after a few hours,
  so a long-running fault shows as an anomaly that closes, not one that stays open.
- Every series is judged as an envelope, whatever it is. An anomaly carries the
  `behaviour` its series is [placed](placing.md) as, so one on a battery or a meter
  can be told from one on a temperature.
- A sensor that stops reporting opens no anomaly: its last value is carried
  forward for six hours and then the series is treated as missing. It is listed
  as silent in the [heartbeats](heartbeats.md) report.
- Back-filled history is not scored live. Use a replay with `--record` to find the
  anomalies in it.

## Replay

Replay runs detection over history exactly as live detection would have, on a
running Horae:

```sh
export HORAE_URL=http://localhost:8750
horae replay --since 2026-11-01T00:00:00Z --until 2026-11-29T00:00:00Z --list
```

Add `--inject` to add synthetic faults to a copy of the data and report how many
were found, how quickly, and how many other anomalies were raised. Use it to compare
forecasters (`--forecaster baseline` against `--forecaster timesfm`) and thresholds
before changing live settings. `--record` stores what a replay finds, marked as
replay so it is kept apart from live anomalies.

An injected fault is a shift held for `--duration` buckets. So that a miss says
something about detection, a fault is only put where detection could see it:

- **On data, in a scored hour.** Every bucket of the fault holds data (a shift added
  to a gap vanishes), and the series already has the day of history it needs to be
  scored.
- **Sized against detection's own floor.** `--magnitude` is in spreads of the series:
  its robust spread over the replayed range, and never less than the spread detection
  gives it (Poisson noise for a count, the sensor's resolution for a reading, and the
  spread its switches need for a reading that moves between levels). A log line
  that is rare therefore gets a burst of several lines, not one.
- **Not on a reading that never changes.** Nothing says what size of shift would be a
  fault there.

The report's `injection` gives the recall overall and `by_kind` (counts and
readings), and `series_without_faults` says how many series got none and why
(`flat`, `nowhere_to_put_one`). With `--list`, `fault_list` has one entry per fault:
its series, start, shift, where in the forecast's hour it began (`bucket_of_hour`),
whether it was found, and how soon.

A replay runs inside the running Horae and shares its memory and its forecast
server with live detection. Start with a week, or a `--series` glob, on a small
machine.

## Forecast server

On the machine with the GPU:

```sh
pip install '.[worker]'
HORAE_WORKER_TOKEN=<token> horae worker        # listens on port 8760
```

or `docker compose -f compose.worker.yaml up -d`. It downloads TimesFM 3.0 (1.3 GB) from
Hugging Face on first start. Then point the core at it with `HORAE_FORECAST_URL` and
`HORAE_FORECAST_TOKEN`.

TimesFM runs `HORAE_WORKER_BATCH` series through the GPU together (128 by default;
TimesFM's own default is one at a time, which made a forecast of 600 series take over
a minute and a half on an RTX 4090). Lower it if the GPU runs out of memory.

If a forecast fails, detection uses the baseline for that hour and tries the server
again five minutes later. A request that times out or meets a server error is tried
once more first. `GET /v1/health` on the core reports, under
`detection.forecast_server`:

| Field | Meaning |
|---|---|
| `reachable` | The server answers a health check. |
| `in_use` | The latest forecast came from the server. `false` means detection fell back to the baseline, even if the server is reachable: a server can answer a health check and still be too slow for a forecast of every series. |
| `last_error`, `last_failure` | Why and when a forecast last failed. Cleared once one succeeds. |
| `retry_at` | When the server will be tried again. |

The server's own health reports its `model`, `device` and `batch`.

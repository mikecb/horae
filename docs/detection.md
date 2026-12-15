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

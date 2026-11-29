# Horae

An eventing engine that turns event streams into explained, tested beliefs about a
system. Named after the Greek goddesses of the seasons and natural order.

See [design.md](design.md) for the design, and
[docs/integrations/home-assistant.md](docs/integrations/home-assistant.md) for the
brief the Home Assistant integration is built from.

## Status

Milestones 1 and 2 of the design are built: Horae takes events in, stores them, and
flags anomalies. It does not yet form or test hypotheses.

- HTTP ingest of events and readings, with retries de-duplicated.
- Bulk back-fill of history, marked so it is never treated as live.
- Syslog listener over UDP and TCP (RFC 3164 and RFC 5424).
- Streaming log template mining: each log line is assigned a template.
- Entities and relations (the topology), declared through the API.
- Series: readings averaged, and log templates counted, in five-minute buckets.
- Anomaly detection: each series is scored against a forecast, and a run of
  buckets outside it becomes an anomaly record.
- Two forecasters: a seasonal baseline that runs in the core, and TimesFM served
  from a machine with a GPU. The core falls back to the baseline when that server
  is unreachable.
- A replay harness that runs detection over stored history, with optional injected
  faults to measure how well a forecaster and threshold perform.

The TimesFM forecast server has only been tested against a stand-in model. It has
not been run with the real model, and the container images have not been built.

## Run

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
export HORAE_TOKENS=$(.venv/bin/horae token)
.venv/bin/horae serve
```

Or with containers: put `HORAE_TOKENS=<token>` in `.env`, then `docker compose up -d`.

The API is on port 8750. Interactive documentation is at `/v1/docs` and the OpenAPI
document, which is the contract for clients, is at `/v1/openapi.json`.

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' \
  -d '{"events":[{"time":"2026-11-29T14:03:11Z","source":"home_assistant",
       "entity":"sensor.living_room_temperature","value":21.4,"unit":"°C"}]}' \
  http://localhost:8750/v1/events
```

## Detection

Events become series: `reading:<entity>` is the mean reading per bucket, and
`template:<id>` is the count of matching log lines per bucket. Once a series has a
day of history, each completed bucket is scored against a forecast made from earlier
data only. Three consecutive buckets more than four forecast standard deviations out
open an anomaly; it closes once the series is back inside for more than two buckets.

Things to know:

- Forecasts are made once an hour for the hour ahead, so TimesFM is called about once
  an hour for all series together.
- A persistent shift is absorbed into the baseline's expectation after a few hours,
  so a long-running fault shows as an anomaly that closes, not one that stays open.
- A sensor that stops reporting is not yet detected: its last value is carried
  forward for six hours and then the series is treated as missing.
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

or `docker compose -f compose.worker.yaml up -d`. It downloads TimesFM 2.5 from
Hugging Face on first start. Then point the core at it with `HORAE_FORECAST_URL` and
`HORAE_FORECAST_TOKEN`. `GET /v1/health` on the core reports whether it is reachable.

## Configuration

Set through environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `HORAE_TOKENS` | none | Comma-separated bearer tokens the API accepts. Required. |
| `HORAE_AUTH_DISABLED` | off | Set to `1` to accept unauthenticated requests. Development only. |
| `HORAE_DATA_DIR` | `data` | Where the stores live. |
| `HORAE_HOST`, `HORAE_PORT` | `0.0.0.0`, `8750` | API listen address. |
| `HORAE_SYSLOG_UDP_PORT`, `HORAE_SYSLOG_TCP_PORT` | `5514` | Syslog listen ports. `0` disables one. |
| `HORAE_SYSLOG_HOST` | `0.0.0.0` | Syslog listen address. |
| `HORAE_DUCKDB_MEMORY_LIMIT` | `512MB` | Memory cap for the event store. |
| `HORAE_DUCKDB_THREADS` | `2` | Threads the event store may use. |
| `HORAE_RETENTION_DAYS` | `0` | Delete events older than this. `0` keeps everything. |
| `HORAE_BUCKET_SECONDS` | `300` | Width of the buckets series are aggregated into. |
| `HORAE_DETECT_ENABLED` | `1` | Set to `0` to turn live detection off. |
| `HORAE_DETECT_THRESHOLD` | `4.0` | Deviation that counts as outside the forecast, in standard deviations. |
| `HORAE_DETECT_MIN_BUCKETS` | `3` | Consecutive buckets outside the forecast that open an anomaly. |
| `HORAE_HISTORY_DAYS` | `28` | History each forecast is made from. |
| `HORAE_FORECAST_HORIZON` | `12` | Buckets forecast from each origin. |
| `HORAE_FORECAST_URL` | none | Forecast server address. Unset uses the baseline only. |
| `HORAE_FORECAST_TOKEN` | none | Bearer token for the forecast server. |
| `HORAE_FORECAST_CONTEXT` | `2048` | Buckets of history sent to the forecast server. |

The forecast server reads `HORAE_WORKER_TOKEN`, `HORAE_WORKER_HOST`,
`HORAE_WORKER_PORT` (`8760`), `HORAE_WORKER_MODEL` and `HORAE_WORKER_MAX_CONTEXT`.

Syslog has no authentication, so expose its port only on a trusted network.
RFC 3164 timestamps carry no time zone and are read in the zone of the machine
running Horae; set `TZ` to match the devices that send them.

## Test

```sh
.venv/bin/pytest
```

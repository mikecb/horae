# Horae

An eventing engine that turns event streams into explained, tested beliefs about a
system. Named after the Greek goddesses of the seasons and natural order.

See [design.md](design.md) for the design, and
[docs/integrations/home-assistant.md](docs/integrations/home-assistant.md) for the
brief the Home Assistant integration is built from.

## Status

Milestones 1 to 4 of the design are built: Horae takes events in, stores them, flags
anomalies, proposes hypotheses for them and tests those against history. It does not
yet recommend what to do, and it never acts on the system it watches.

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
- Hypothesis testing: name an effect and the candidate causes, and Horae weighs them
  against one another, against coincidence, and against a cause nobody has proposed.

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

## Hypotheses

A *rival set* is one effect to explain and the hypotheses competing to explain it.
Each hypothesis claims the effect behaves differently when some condition holds.

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "title": "Why does the hallway get cold?",
  "effect": {"kind": "series", "series": "reading:sensor.hall_temperature"},
  "hypotheses": [{
    "title": "The back door is open",
    "condition": {"kind": "state", "entity": "binary_sensor.back_door", "state": "on"},
    "direction": "decreases"
  }]
}' http://localhost:8750/v1/rival-sets
```

The reply gives each rival a probability, most likely first, with the evidence
behind it. Open sets are re-tested every hour as data arrives.

Effects and conditions are built from the same signals:

| Signal | Meaning |
|---|---|
| `series` | A reading series or a log template's count (effects only). |
| `exceeds` | A reading series is above or below a limit. |
| `anomaly` | An anomaly is recorded on a series or entity. |
| `state` | An entity is in a given state. |
| `event` | A matching event occurred, such as a change or a log template. |
| `after` | Everything from a moment onward: a change point (conditions only). |

A hypothesis may also give a lag (the effect follows the condition by up to so many
seconds) and a direction.

How to read the results:

- **Two rivals are always present.** *Coincidence* says the effect is unrelated to any
  listed cause. *A cause that has not been proposed* says the effect comes and goes
  for a reason nobody has listed. If your hypotheses explain the effect poorly, one of
  these wins, and the probabilities do not falsely add up to certainty.
- **Supported means associated, not proven.** All evidence so far comes from watching,
  which every result marks as `observational`. Only a deliberate test can show cause.
- **Time of day is controlled for.** Windows are compared only with others in the same
  part of the day, so a condition that merely follows the clock cannot take credit
  for a daily rhythm. One that only ever varies with the clock is reported as
  untestable.
- **Supported needs repetition.** A hypothesis is only marked supported at 90%
  probability and after its condition held in at least three windows with the effect.
  A single coincidence in time stays at `testing`, however well it fits.
- **A hypothesis cannot be edited** after it is registered, so what it predicts is
  fixed before it is tested. Pass `discovered_from` to keep the data that suggested a
  hypothesis out of the test.
- **`anomaly` signals only see recorded anomalies.** For history, run a replay with
  `--record` first.

In simulation, with three unrelated but persistent conditions offered as causes of an
effect with a daily rhythm, a false cause reached 90% in under 0.5% of cases for
readings and on/off effects, and in about 2% for counts with strong hidden
autocorrelation. A real cause of moderate size was found in 59% to 99% of cases,
least often when the effect was itself strongly autocorrelated.

## Proposing hypotheses

When a live anomaly opens, Horae starts a rival set for the affected series and fills
it with candidates. `POST /v1/anomalies/{id}/investigate` does the same on demand,
which is how to investigate an anomaly found by a recorded replay.

- **Statistical candidates** are things that happened in the two hours before: a
  change event, an entity changing state, an anomaly on another series. Each is
  weighted by how close it was in time and in the topology, so declaring relations
  between entities makes the proposals better. The eight heaviest are added.
- **LLM candidates** are added if a backend is configured. The model is shown the
  anomaly, nearby entities, recent state changes and events, and what is already
  proposed, and may suggest up to five more. It is given no tools.

Every candidate becomes an ordinary hypothesis and is tested like any other. Three
rules keep the search honest:

- **Priors shrink with the search.** The statistical candidates share one unit of
  prior between them, as do the LLM's. The more that are considered, the less each
  starts with.
- **The incident is not its own proof.** The lead-up to the anomaly and everything
  since is kept out of the tests, because that is the data the candidates were picked
  from. A candidate is judged on whether history shows the same pattern, and on data
  that arrives afterwards. A one-off cause therefore starts as untestable.
- **An LLM proposal must compile.** It is admitted only if it names a testable
  condition on a series or entity that exists, and is not the effect restated.
  Anything else is kept as a note on the rival set, with the reason.

Text from logs and devices is passed to the model as data. Since the model has no
tools and its output is validated before use, the most a hostile log line can do is
add a poor hypothesis, which the test then weighs like any other.

### LLM backends

| `HORAE_LLM_BACKEND` | Uses | Needs |
|---|---|---|
| `claude-code` | Claude on your subscription, through the Claude Code CLI run headless with all tools off. | The `claude` command, and a login. For a service, run `claude setup-token` once and set `CLAUDE_CODE_OAUTH_TOKEN`. |
| `anthropic` | Claude through the Anthropic API. Defaults to `claude-opus-5-5`. | `pip install '.[anthropic]'` and `ANTHROPIC_API_KEY`. |
| `ollama` | A local model. | `HORAE_LLM_MODEL` and `HORAE_OLLAMA_URL`. The model must support structured output. |

With `claude-code`, Horae removes `ANTHROPIC_API_KEY` from the CLI's environment, so
the subscription is used even if a key is set. With `anthropic`, a request the model
declines on safety grounds is retried on the API's default fallback model. Calls are
capped at `HORAE_LLM_MAX_PER_HOUR`; `GET /v1/health` reports the count and last error.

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
| `HORAE_PROPOSE_AUTO` | `1` | Propose hypotheses whenever a live anomaly opens. |
| `HORAE_PROPOSE_LOOKBACK` | `7200` | Seconds before an anomaly searched for candidate causes. |
| `HORAE_LLM_BACKEND` | none | `claude-code`, `anthropic` or `ollama`. Unset uses no LLM. |
| `HORAE_LLM_MODEL` | backend default | Model name or alias. Required for `ollama`. |
| `HORAE_LLM_MAX_PER_HOUR` | `6` | Cap on LLM calls. |
| `HORAE_OLLAMA_URL` | `http://127.0.0.1:11434` | Where Ollama is listening. |

The forecast server reads `HORAE_WORKER_TOKEN`, `HORAE_WORKER_HOST`,
`HORAE_WORKER_PORT` (`8760`), `HORAE_WORKER_MODEL` and `HORAE_WORKER_MAX_CONTEXT`.

Syslog has no authentication, so expose its port only on a trusted network.
RFC 3164 timestamps carry no time zone and are read in the zone of the machine
running Horae; set `TZ` to match the devices that send them.

## Test

```sh
.venv/bin/pytest
```

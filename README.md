# Horae

[![CI](https://github.com/mikecb/horae/actions/workflows/ci.yml/badge.svg)](https://github.com/mikecb/horae/actions/workflows/ci.yml)

An eventing engine that turns event streams into explained, tested beliefs about a
system. Named after the Greek goddesses of the seasons and natural order.

See [design.md](design.md) for the design, and
[docs/integrations/home-assistant.md](docs/integrations/home-assistant.md) for the
brief the Home Assistant integration is built from.

## Status

Milestones 1 to 7 of the design are built: Horae takes events in, stores them, flags
anomalies, proposes hypotheses, tests them against history, and recommends what to
test or do next, weighed against the objectives you declare. With actions switched on, it can also ask a client to carry out a
plan that a person has approved. It never touches the watched system itself and
holds no credentials for it.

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
  these wins.
- **Causes are not exclusive.** Two conditions can both drive an effect, so Horae
  also weighs each pair of causes together. A cause's probability is the chance it is
  among the real causes, and these do not add up to one. The evidence lists the
  best-fitting combinations under `models`.
- **Two hypotheses can describe one cause.** "The fan is on" and "the fan is off" are
  the same claim from two sides. The one that fits more sharply takes the probability,
  and the other is marked `overshadowed` in the evidence and left at `testing`. It is
  not called refuted, because by itself it explains the effect.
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
effect with a daily rhythm, a false cause reached 90% in at most 1% of cases for
readings and on/off effects, and in up to 3% for counts with strong hidden
autocorrelation. A real cause of moderate size was found in 61% to 99% of cases,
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

## Recommendations

After every test of a rival set, Horae works out what is worth doing next and lists it
at `GET /v1/recommendations`, best first. There are three kinds:

- **test**: deliberately hold a cause's condition on and off, and see whether the
  effect follows. Each comes with the expected information in bits, the chance the
  test settles the matter, the effort and the risk.
- **remedy**: act on a supported cause, when the effect is in the direction of the
  anomaly that raised the question.
- **investigate**: look for more candidates, when "a cause that has not been
  proposed" is the leading explanation.

`POST /v1/recommendations/{id}/accept`, `/reject` and `/done` record what you decided.
A rejected recommendation is not made again. Each recommendation keeps the
probability that justified it, so its track record can be judged later.

**Deliberate tests are how "associated" becomes "causes".** Watching cannot tell a
cause from something that merely travels with one, so Horae treats even a strongly
supported association as only 50% likely to be causal until it has been tested. To
run a test, hold the condition on and off for a few windows at times you choose
without regard to the effect, and report each stretch:

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "hypothesis_id": 3, "held": true,
  "since": "2026-11-29T14:00:00Z", "until": "2026-11-29T15:00:00Z"
}' http://localhost:8750/v1/interventions
```

Horae judges the test against predictions it had already made: if the condition is a
cause, the forced windows should look like the untouched windows of the same kind; if
not, forcing it should change nothing. Three forced windows are the minimum for a
verdict. A verdict overrides the observational status either way and marks the
hypothesis `interventional`. Undoing something without re-applying it, such as rolling
back an update, counts as a weaker *reversal* test.

**Horae cannot invent an action.** A test or remedy is only recommended if a domain
pack declares a *lever* matching the hypothesis's condition. The built-in packs cover
doors, windows, switches, fans, lights and thermostats (`hvac`) and undoing a change
(`network`). `GET /v1/levers` lists them, including which a client may be asked to set. To add or replace packs, put JSON files
shaped like those in `src/horae/packs/` in a directory and set `HORAE_PACKS_DIR`.
A hypothesis about something no lever can set, such as a log line, gets no test.

## Objectives

An objective says what the site is trying to achieve. There are three kinds, each in
its own units. They are never converted into one another or added up.

| Kind | What it says | Example |
|---|---|---|
| `limit` | A series must never cross a bound. | No room below 32 °F. |
| `slo` | A condition holds for a target share of a rolling window. | The hall is between 68 and 72 °F for 95% of each week. |
| `budget` | A quantity summed over a day, week or month stays under a cap. | At most 900 kWh a month. |

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "name": "No freezing", "kind": "limit", "importance": "protect",
  "series": "reading:sensor.*_temperature", "min": 32
}' http://localhost:8750/v1/objectives

curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "name": "Hall comfort", "kind": "slo", "series": "reading:sensor.hall_temperature",
  "min": 68, "max": 72, "target": 0.95, "window_seconds": 604800,
  "when": [{"kind": "state", "entity": "person.anyone", "state": "home"}]
}' http://localhost:8750/v1/objectives

curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "name": "Heating energy", "kind": "budget", "series": "reading:sensor.hvac_power",
  "cap": 900, "period": "month", "rate": true, "scale": 0.001, "unit": "kWh"
}' http://localhost:8750/v1/objectives
```

`GET /v1/objectives` lists them highest-ranked first, each with its standing: `ok`,
`at_risk`, `breached` or `unknown`.

- **A limit** is at risk when its recent trend would reach the bound within six hours.
  A pattern in `series` covers many sensors and reports the worst.
- **A service-level objective** has an error budget: the share of the window it may
  miss. It is at risk when it is burning that budget faster than allowed over both
  the last hour and the last six, and breached when the budget is gone. `when` counts
  only times when one of the given conditions holds, such as someone being home.
  It can also be declared on a `signal`, for example an entity not being unavailable.
- **A budget** is at risk when spending at the current pace would pass the cap by the
  end of the period. Set `rate` for a series that is a rate, such as watts.

A gap in the data is unknown. It counts neither for nor against an objective.

### What objectives change

- **Anomalies are triaged.** Each anomaly reports the objectives on its series and an
  `importance`: `urgent` if one of them is at risk or breached, `relevant` if they are
  fine, `informational` if it touches none.
- **Recommendations are weighed against them.** Each recommendation lists its
  `effects`: what it is expected to do to every objective on the same series, in
  that objective's units.
- **Rank decides, not a sum.** Limits come first, then service-level objectives, then
  budgets. Service-level objectives are ordered most conservative first: by
  `importance` (`protect`, `available`, `comfort`, `efficiency`), then the stricter
  target, then whichever has less error budget left. `priority` overrides this.
- **A remedy that harms a higher-ranked objective is not offered.** Turning a heater
  off to help comfort is withheld if it would take the room below its limit.
- **Act now, or test first.** A cheap remedy for something in trouble is ranked
  first. If the objective is in no hurry, or the remedy takes effort, the test is
  ranked above it.
- **Tests spend error budget on purpose, within an allowance.** A test may use up to
  `test_share` of an objective's error budget (10% by default). No test is offered
  if it would put a limit at risk, if the objective is already at risk or has less
  than half its budget left, or if it would use more than is left of a budget.
- **A trade between equals is yours.** When a remedy helps one objective at the cost
  of another of the same rank, it says so and leaves the choice to you.

With no objectives declared, none of this applies and Horae behaves as before.

### Predicted against realized

Each remedy marked done is held to its prediction. `GET /v1/outcomes` lists what it
was expected to change and what was then seen: the average level of the effect in
the six windows after, against the six before. This is a before-and-after
comparison, not a controlled one, so read a single outcome with care. Its purpose is
the track record across many.

### Limits of this version

- Effects are only worked out for objectives on the same series as the effect being
  explained. What turning a fan off does to the energy budget is predicted only when
  the question was about energy.
- Effects on limits and bands are judged on hourly averages, so a brief excursion
  inside an hour is missed.
- Objectives rank recommendations within a question. They do not yet plan a schedule.

## Actions

Actions are off by default. With `HORAE_ACTIONS=approve`, a recommendation marked
`executable` can be approved for a client to carry out:

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8750/v1/recommendations/7/approve
```

The reply lists every action the plan will ask for and when, so you see exactly what
you are approving. One approval covers the whole plan.

- **A test plan** holds a device in each of its two states for the planned number of
  windows, in random order, each starting on a window boundary, then puts the device
  back as it was. Each stretch it holds is recorded as a deliberate test, so the plan
  ends with a verdict on whether the condition causes the effect.
- **A remedy plan** is one action, carried out at once. It can be undone later with
  `POST /v1/actions/{id}/rollback`.

**Horae does not carry anything out.** It publishes the actions. A client polls
`GET /v1/actions?due=true`, claims each one with `POST /v1/actions/{id}/claim`, does
it, and reports with `POST /v1/actions/{id}/result`. For a home, that client is the
Home Assistant integration, which keeps its own allow-list of what it will do.

What keeps this safe:

- **Only declared levers.** A plan can only be approved if a pack marks the lever
  `actuated`. Built in, that is switches, fans, lights and input booleans. Doors,
  thermostats and undoing a change stay by hand.
- **It must be able to put things back.** Horae refuses to act on a device whose
  current state it has not seen.
- **Failure stops the plan.** If a step fails, is refused, is not claimed within ten
  minutes or never reports back, the rest is dropped and the device is put back.
- **Limits.** One plan at a time per device, and two per device per day by default.
  A lever may also declare preconditions that must hold.
- **Stop everything.** `POST /v1/actions/halt` abandons every plan in progress, puts
  changed devices back, and blocks new approvals until `POST /v1/actions/resume`.
  `POST /v1/recommendations/{id}/cancel` stops a single plan.
- **An audit log.** `GET /v1/audit` lists every approval, claim, result, cancellation
  and halt with who did it. Give each client its own token, written `name:token` in
  `HORAE_TOKENS`, so the log can tell them apart.

Limits worth knowing: any valid token can both approve and carry out, so separation
between you and the integration rests on the integration asking you first. And Horae
cannot see someone flipping the device by hand in the middle of a test window.

## Event stream

`GET /v1/stream` is a server-sent event stream that tells a client when something
changes, so it does not have to poll.

```sh
curl -N -H "Authorization: Bearer $HORAE_TOKENS" http://localhost:8750/v1/stream
```

```
id: 0
event: hello
data: {"version": "0.1.0"}

id: 1
event: anomaly.opened
data: {"anomaly_id": 12, "series": "reading:sensor.hall_temperature"}
```

Events are notices, not records: each names what changed and carries its id, and the
client fetches the record from its own endpoint.

| Event | Sent when |
|---|---|
| `hello` | The client connects. |
| `anomaly.opened`, `anomaly.closed` | A live anomaly opens or closes. |
| `rival_set.tested` | A rival set has been tested, so its probabilities may have moved. |
| `recommendation.opened`, `recommendation.<status>` | A recommendation is made, or its status changes. |
| `action.approved`, `action.due`, `action.<status>` | An action is created, falls due, or changes status. |
| `actions.halted`, `actions.resumed` | Everything is stopped, or allowed again. |
| `objective.<status>` | An objective's standing changes, for example to `at_risk`. |
| `resync` | The client fell behind and events were dropped. Refetch everything. |

Things to know:

- A comment line is sent every 15 seconds to keep the connection open.
- Events are not replayed. After a reconnect, refetch what you show.
- `action.due` is announced within 30 seconds of an action falling due. A client that
  carries out actions should still poll `GET /v1/actions?due=true` now and then, in
  case it was not connected at that moment.
- When Horae stops it drops stream connections after at most five seconds.
- Anomalies recorded by a replay are not announced.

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
| `HORAE_TOKENS` | none | Comma-separated bearer tokens the API accepts. Required. Write `name:token` to name a client in the audit log. |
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
| `HORAE_ACTIONS` | `off` | `approve` lets a client carry out plans a person has approved. |
| `HORAE_PACKS_DIR` | none | Directory of extra domain packs. A pack with a built-in pack's name replaces it. |

The forecast server reads `HORAE_WORKER_TOKEN`, `HORAE_WORKER_HOST`,
`HORAE_WORKER_PORT` (`8760`), `HORAE_WORKER_MODEL` and `HORAE_WORKER_MAX_CONTEXT`.

Syslog has no authentication, so expose its port only on a trusted network.
RFC 3164 timestamps carry no time zone and are read in the zone of the machine
running Horae; set `TZ` to match the devices that send them.

## Develop

```sh
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format .
```

`pre-commit install` runs the same lint and formatting before each commit. Changes go
in by pull request to `main`. CI runs on every pull request and on `main`: lint, the
tests on Python 3.11 to 3.13, and a build and smoke test of the container image.

## Licence

MIT. See [LICENSE](LICENSE).

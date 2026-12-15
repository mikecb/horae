# Configuration

Every setting, with its default. Back to the [README](../README.md).

Set through environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `HORAE_TOKENS` | none | Comma-separated bearer tokens the API accepts. Required. Write `name:token` to name a client in the audit log. |
| `HORAE_AUTH_DISABLED` | off | Set to `1` to accept unauthenticated requests. Development only. |
| `HORAE_DATA_DIR` | `data` | Where the stores live. |
| `HORAE_HOST`, `HORAE_PORT` | `0.0.0.0`, `8750` | API listen address. |
| `HORAE_SYSLOG_UDP_PORT`, `HORAE_SYSLOG_TCP_PORT` | `5514` | Syslog listen ports. `0` disables one. Over TCP a message may be at most 64 KiB; a sender that claims more is disconnected, and counted as `oversized` in health. |
| `HORAE_SYSLOG_HOST` | `0.0.0.0` | Syslog listen address. |
| `HORAE_DUCKDB_MEMORY_LIMIT` | `512MB` | Memory cap for the event store, a size such as `512MB` or `2GB`. Anything else stops Horae at start. |
| `HORAE_MAX_BODY_BYTES` | `33554432` (32 MiB) | The largest request body accepted. A larger one gets 413 as soon as it passes the limit. |
| `HORAE_DUCKDB_THREADS` | `2` | Threads the event store may use. |
| `HORAE_RETENTION_DAYS` | `0` | Delete raw events older than this, once they are rolled up into the hourly and daily summaries. `0` keeps them all. See [Long history](history.md). |
| `HORAE_KEEP_HOURLY_DAYS` | `1825` | How long hourly summaries are kept. `0` keeps them forever. |
| `HORAE_KEEP_DAILY_DAYS` | `0` | How long daily summaries are kept. `0` keeps them forever. |
| `HORAE_TIMEZONE` | host's zone | The site's time zone, an IANA name such as `Europe/London`. It sets where a day begins: for daily summaries, budgets and calendar conditions. A site in the access file can set its own `timezone`. An unknown name stops Horae at start. |
| `HORAE_BUCKET_SECONDS` | `300` | Width of the buckets series are aggregated into. |
| `HORAE_DETECT_ENABLED` | `1` | Set to `0` to turn live detection off. |
| `HORAE_DETECT_THRESHOLD` | `4.0` | Deviation that counts as outside the forecast, in standard deviations. |
| `HORAE_DETECT_MIN_BUCKETS` | `3` | Consecutive buckets outside the forecast that open an anomaly. |
| `HORAE_HISTORY_DAYS` | `28` | History each forecast is made from. |
| `HORAE_FORECAST_HORIZON` | `12` | Buckets forecast from each origin. |
| `HORAE_FORECAST_URL` | none | Forecast server address. Unset uses the baseline only. |
| `HORAE_FORECAST_TOKEN` | none | Bearer token for the forecast server. |
| `HORAE_FORECAST_CONTEXT` | `2048` | Buckets of history sent to the forecast server. |
| `HORAE_FORECAST_BATCH` | `128` | Series sent to the forecast server in one request. Each request that times out or meets a server error is tried once more. |
| `HORAE_WORLD_URL` | none | Model server address for the learned world model. Unset uses the fitted baseline only. |
| `HORAE_WORLD_TOKEN` | none | Bearer token for it. |
| `HORAE_LATITUDE`, `HORAE_LONGITUDE` | none | Where the site is, in degrees, north and east positive. Needed for hypotheses about day length (latitude) or whether the sun is up (both). A site in the access file can set its own `latitude` and `longitude`. `GET /v1/health` says under `calendar` which of these conditions the site allows, without the location. |
| `HORAE_PROPOSE_AUTO` | `1` | Propose hypotheses whenever a live anomaly opens. |
| `HORAE_PROPOSE_LOOKBACK` | `7200` | Seconds before an anomaly searched for candidate causes. |
| `HORAE_LLM_BACKEND` | none | `claude-code`, `anthropic` or `ollama`. Unset uses no LLM. |
| `HORAE_LLM_MODEL` | backend default | Model name or alias. Required for `ollama`. |
| `HORAE_LLM_MAX_PER_HOUR` | `6` | Cap on LLM calls. |
| `HORAE_DECIDER` | `off` | Learned decision model: `off`, `shadow`, `advise` or `rank` ([deciding](deciding.md#a-learned-decision-model)). |
| `HORAE_DECIDER_URL` | none | Its endpoint, speaking the System One API (Clef, Jev, or your own). |
| `HORAE_DECIDER_KEY` | none | Bearer token for it. |
| `HORAE_DECIDER_MODEL` | none | Model name to send, for an endpoint that serves several. |
| `HORAE_DECIDER_MAX_PER_HOUR` | `30` | Cap on calls to it. |
| `HORAE_OLLAMA_URL` | `http://127.0.0.1:11434` | Where Ollama is listening. |
| `HORAE_ACCESS_FILE` | none | A JSON file of further sites and tokens with limited roles. See [Sites, tokens and roles](access.md). |
| `HORAE_OIDC_ISSUER` | none | An OpenID Connect provider whose service clients may read the [feeds](feeds.md), and whose people may sign in to approve. Needed once any feed reader or person is named. |
| `HORAE_OIDC_AUDIENCE` | none | The audience the provider's tokens for Horae carry. Unset, only a client's own token (made out to that client, as Pocket ID issues them) is accepted. |
| `HORAE_PEOPLE` | none | The default site's people, as `name=subject;name=subject`, who sign in with their own token from `HORAE_OIDC_ISSUER` and hold `read`, `propose` and `approve` ([access](access.md#people)). Other sites name theirs in the access file. |
| `HORAE_OIDC_PERSON_CLIENTS` | none | Clients people sign in at, comma-separated: a person's token made out to one of them is accepted as well as one made out to `HORAE_OIDC_AUDIENCE`. |
| `HORAE_FRONTING_TOKENS` | none | Names of tokens in `HORAE_TOKENS` that front people, such as Home Assistant's: they approve only by naming the person in `X-Horae-Person`. |
| `HORAE_APPROVE_NEEDS_PERSON` | off | `1` to let only a person, or a fronting client naming one, approve. |
| `HORAE_FEED_READERS` | none | The default site's feed readers, as `client=feed,feed;client=feed`. Other sites name theirs in the access file. |
| `HORAE_NOMOS_SYSTEM` | none | The Nomos system this site is, given as `site_system` on each anomaly in the `anomalies` [feed](feeds.md), never as its `system`. A site in the access file sets its own `nomos_system`. |
| `HORAE_NOMOS_SYSTEMS` | none | Which Nomos system an entity belongs to, without editing each: `entity:GLOB=sys_…;source:NAME=sys_…;kind:KIND=sys_…;area:NAME=sys_…`, first match wins ([feeds](feeds.md)). A site in the access file sets its own `nomos_systems`. |
| `HORAE_ACTIONS` | `off` | `approve` lets a client carry out plans a person has approved. |
| `HORAE_PACKS_DIR` | none | Directory of extra domain packs. A pack with a built-in pack's name replaces it. |
| `HORAE_PLACING` | `shadow` | Placing signals: `off`, `shadow` (place and report) or `on` (also investigate unasked only anomalies on series placed as an envelope) ([placing](placing.md)). |
| `HORAE_SETTLING` | `shadow` | How questions end: `off`, `shadow` (say how each would end) or `on` (also close those with an outcome and withdraw their recommendations) ([settling](settling.md)). |
| `HORAE_SETTLE_QUIET_DAYS` | `7` | Days with nothing new before a question can end as coincidence or unanswerable. |
| `HORAE_PLACE_LLM_BATCH` | `60` | Unplaced series the LLM is asked about in one call, every half hour while any wait. `0` never asks. |

The forecast server reads `HORAE_WORKER_TOKEN`, `HORAE_WORKER_HOST`,
`HORAE_WORKER_PORT` (`8760`), `HORAE_WORKER_MODEL` (`google/timesfm-3.0-pytorch`),
`HORAE_WORKER_MAX_CONTEXT` (`15360`, the most TimesFM 3 accepts) and
`HORAE_WORKER_BATCH` (`128`, the series TimesFM runs through the GPU together; lower it
if the GPU runs out of memory). It also trains and serves the learned world model.
`HORAE_WORKER_MODEL=none` serves that alone, without loading TimesFM.

Syslog has no authentication, so expose its port only on a trusted network.
RFC 3164 timestamps carry no time zone and are read in the zone of the machine
running Horae; set `TZ` to match the devices that send them.

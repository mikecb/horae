# Horae

An eventing engine that turns event streams into explained, tested beliefs about a
system. Named after the Greek goddesses of the seasons and natural order.

See [design.md](design.md) for the design, and
[docs/integrations/home-assistant.md](docs/integrations/home-assistant.md) for the
brief the Home Assistant integration is built from.

## Status

Milestone 1 of the design: the skeleton. Horae can take events in, normalize and
store them, and serve them back. It does not yet detect anomalies or form hypotheses.

- HTTP ingest of events and readings, with retries de-duplicated.
- Bulk back-fill of history, marked so it is never treated as live.
- Syslog listener over UDP and TCP (RFC 3164 and RFC 5424).
- Streaming log template mining: each log line is assigned a template.
- Entities and relations (the topology), declared through the API.
- Read API for events, templates, entities and relations, and a health endpoint.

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

Syslog has no authentication, so expose its port only on a trusted network.
RFC 3164 timestamps carry no time zone and are read in the zone of the machine
running Horae; set `TZ` to match the devices that send them.

## Test

```sh
.venv/bin/pytest
```

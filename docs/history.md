# Long history

Many causes have yearly cycles, and testing them needs years of data. Raw events
are too large to keep that long, so Horae also keeps every series at two coarser
resolutions, which outlive the raw events.

| Tier | One row per | Kept for (default) |
|---|---|---|
| Raw events | event | `HORAE_RETENTION_DAYS` (`0`, forever) |
| Hourly | series and UTC hour | `HORAE_KEEP_HOURLY_DAYS` (`1825`, five years) |
| Daily | series and local day | `HORAE_KEEP_DAILY_DAYS` (`0`, forever) |

Every series is kept, not a chosen few:

- a reading (`reading:<entity>`) keeps its count, mean, minimum, maximum and spread;
- a state (`state:<entity>`) keeps the seconds spent in each state and how often it changed;
- a log template (`template:<id>`) keeps its count. The text goes with the raw events.

## Local days

A day is a day in the site's time zone, `HORAE_TIMEZONE` (an IANA name such as
`Europe/London`), or `timezone` for a site in the access file. Unset, it is the
host's zone. A day on which the clocks change has 23 or 25 hours. In a zone whose
offset is not a whole number of hours, each hour goes to the day where most of it
falls. The zone also sets where a day begins for objectives' budgets and for
calendar conditions.

## How it is kept

Every 15 minutes, Horae rolls the raw events up into hours, and the hours into
days. Only complete hours are rolled up. When events arrive for an hour already
rolled up, late or by back-fill, that hour and its day are rebuilt. The work is
done in chunks of two weeks, so ingest is never held up for long.

Retention then deletes:

- hourly and daily rows older than their tier is kept for;
- raw events older than `HORAE_RETENTION_DAYS`, but only those already rolled
  up. The latest state of each entity before the cut is kept, so that the time
  spent in it can still be counted.

Hours older than the oldest raw event left are final. An event that arrives for
such an hour is not rolled up, and is deleted at the next pass.

`GET /v1/health` says under `history` how far the roll-up has got, where raw events
begin, and how many rows each tier holds and from when.

## Reading it

`GET /v1/series/{id}?resolution=hourly` (or `daily`) reads a tier, with `since` and
`until`. Each point has its start `time`, `count`, and `origin`: `events` if it was
rolled up from raw events, `summary` if it was sent as one. A reading also has
`value` (the mean), `min`, `max` and `std`. A state has `states`, the seconds spent
in each, and `count`, the number of changes. Without `resolution`, the series is
read from raw events on the bucket grid, as detection sees it.

Rival sets whose windows are whole days are tested on the daily summaries, so
hypotheses can be tested over years. See [Hypotheses](hypotheses.md#over-years).

## Renamed entities

Over years, entities are renamed. When one is, a connector (or a person, with the
`ingest` role) tells Horae:

```json
POST /v1/aliases
{"old": "sensor.boiler_temperature", "new": "sensor.heater_temperature"}
```

- Its history moves to the new id: raw events, hourly and daily summaries. Hours that
  still have raw events are summarized again from them. Older summaries are added
  together, so an hour in which both ids reported counts both.
- Events still sent under the old id are stored under the new one.
- Hypotheses, objectives and series reads that name the old id read the new one.
- Renaming in turn is followed: if `a` became `b` and `b` becomes `c`, `a` is now `c`.
  Renaming an id back to one of its former names is refused (409).
- It cannot be undone, so it is written in the audit log. `GET /v1/aliases` lists
  every former id and the id it goes by now.
- The old entity's own record and relations stay until they are deleted
  (`DELETE /v1/entities/{id}`). Log templates are not aliased.

## Sending years of history

Many systems already keep long summaries. A connector can send them to
`POST /v1/summaries`, so that a site starts with years of history instead of
waiting for it:

```json
{"resolution": "hour",
 "summaries": [
   {"series": "reading:sensor.living_room_temperature",
    "start": "2023-01-01T00:00:00Z", "mean": 19.4, "min": 18.9, "max": 20.1}
 ]}
```

- One row per reading series and UTC hour, `start` at the start of the hour. At
  most 10,000 a request. `count`, if known, is how many readings the hour summarizes.
- A summary fills an hour that has no raw events. Where raw events exist, they win,
  now or when they are rolled up later.
- Sending an hour again replaces it, so a back-fill can resume with an overlap.
- Hours not yet complete, and hours older than the hourly tier is kept, are skipped.
- A summary has no spread, so the tiers treat it as `count` readings at the mean.
  Levels and trends are right; the spread within the hour is not known.

The response says how many were stored and how many skipped. The `ingest` role is
needed.

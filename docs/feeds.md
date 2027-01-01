# Feeds for the platform

What Horae publishes for the other systems in the platform: Aletheia (risk), Nomos
(posture) and Pallas (policy). Back to the [README](../README.md).

Those systems never call each other. Each publishes feeds in one shape, set out in
Pallas's [FEED-CONVENTION.md](https://github.com/mikecb/pallas/blob/main/FEED-CONVENTION.md),
and a reader pulls on its own schedule. Horae publishes in the same shape, so the
readers they already have can follow it. A feed endpoint accepts nothing: anything
another system wants changed in Horae is asked of a person, in Horae.

## The feeds

| Feed | One record per | Readers |
|---|---|---|
| `readings` | indicator | Aletheia |
| `anomalies` | live anomaly | Aletheia, Nomos |
| `agent-work` | call of the built-in LLM, and thing that came of one | none yet |

Each feed belongs to a site, like everything else in Horae. A reader is granted one
site's feeds and sees only those.

## The endpoints

```
GET /feeds/v1/{feed}/snapshot               every record, then a trailer
GET /feeds/v1/{feed}/snapshot?as_of=TIME    the records as they were at that time
GET /feeds/v1/{feed}/changes?after=CURSOR[&limit=N]
                                            the lines after that cursor, in order, at
                                            most N (default and most 10,000), then a trailer
```

Each answers JSON Lines (`application/x-ndjson`), in the line FEED-CONVENTION v0.3
fixes. There are no other parameters: an unknown one, a missing `after` or a `limit`
outside 1 to 10,000 is refused with 400.
`as_of` is a date or an ISO time (UTC if no zone is given), in recorded time: what
Horae had published then.

## The line

```json
{"feed": "readings", "v": 1, "cursor": "1834", "op": "upsert",
 "recorded_at": "2026-12-09T12:01:00.000000Z", "effective_at": "2026-12-09T12:01:00.000000Z",
 "key": {"indicator": "horae:default:anomalies.open"},
 "record": {"indicator": "horae:default:anomalies.open", "name": "Open anomalies",
            "value": 2, "unit": "count", "at": "2026-12-09T12:01:00.000000Z",
            "ref": null, "site": "default"}}
```

- **Cursor.** A number, given in order. A reader keeps the last one it processed and
  asks for what came after. One sequence runs through every feed of a site, so a
  cursor from one feed can be compared with, or given to, another feed of the same
  site. Cursors of different sites are unrelated.
- **Repeatable.** Lines are never rewritten. Asking again from an old cursor returns
  the same lines.
- **No gap.** A snapshot ends with
  `{"feed": "readings", "v": 1, "trailer": true, "cursor": "1834", "count": 9, "more": false}`,
  the cursor it is consistent with. Take a snapshot, then follow changes from there.
- **Paged.** A page of changes ends with a trailer too: its `cursor` is the last
  line's (or `after`, when there were none), and `more: true` means ask again from
  it. Keep the cursor after each page. A response without its trailer was cut short.
- **Absent is said.** Every field is on every line. A value Horae does not have is
  `null`: the anomaly counts while detection is off, or the standing of an objective
  it cannot evaluate.
- **Retired, not deleted.** When a record ends (an objective is removed or disabled,
  an anomaly closes), a line with `op: "retire"` repeats its last record. It stays
  in snapshots.
- **Version.** `v` is 1. Fields may be added; none is repurposed or removed within a
  version.

## `readings`

Numbers about the site that a risk register can read as indicators. Horae says
nothing about what they mean for risk: which condition an indicator measures, and
the bands that map its values onto that condition's states, are decided by the reader.

| Indicator | Unit | Value |
|---|---|---|
| `horae:{site}:anomalies.open` | `count` | Live anomalies open now |
| `horae:{site}:anomalies.opened_24h` | `count` | Live anomalies that began in the last 24 hours |
| `horae:{site}:system.{sys}.anomalies.open` | `count` | Of those open, the ones on an entity that belongs to Nomos system `{sys}` |
| `horae:{site}:system.{sys}.anomalies.opened_24h` | `count` | Of those that began in the last 24 hours, the ones on that system |
| `horae:{site}:objective.{id}.standing` | `level` | 0 ok, 1 at risk, 2 breached; `null` if unknown |
| `horae:{site}:objective.{id}.remaining_share` | `share` | For a service-level objective or a budget: the share of its allowance left, below 0 once overspent |

A system is counted when the site's `nomos_systems` rules name it, when an
anomaly's entity belongs to it (by the same rule `anomalies` uses for `system`),
and from then on: a count that falls to none says 0 rather than vanishing. An
anomaly on no system counts only for the site.

Each anomaly count says what it counts, in the `anomalies` feed's own fields, so
a reader that reads both feeds can weigh an anomaly a reading already counts once:

```json
"counts": {"feed": "anomalies", "status": ["open"], "started_within_hours": null,
           "site": "default", "system": "sys_01JE6Z3K8Q"}
```

`status` is the statuses counted (null for any), `started_within_hours` how
recently it began (null for any time), and `system` null for the whole site. An
objective's readings count no records, and their `counts` is null.

The site is in the indicator, so indicators from two sites, or two Horae instances
with differently named sites, do not collide in a reader. An objective is named by
its id, which survives a rename; its name is in `name`.

Horae works the readings out every minute, after it refreshes the objectives, and
records a line only for a reading whose value, or what it counts, changed. A reader
takes a reading as holding until the feed says otherwise. `at` is when the value was
worked out.

## `anomalies`

One record per live anomaly (not those found by a replay). A line is recorded when
an anomaly opens, keyed `{"id": "horae:{site}:anomaly:{n}"}`, and a retiring line
when it closes, with its final peak and end. An anomaly growing while it is open
is not a change. `effective_at` is when it began, or for the retiring line when it
ended. With detection off nothing opens or closes, so nothing is published.

```json
{"id": "horae:default:anomaly:412", "anomaly": 412, "site": "default",
 "system": "sys_01JE6Z3K8Q", "site_system": "sys_01JE6Z3HOME", "entity": "sensor.nas_cpu",
 "entity_kind": "host", "entity_name": "NAS", "mac": "aa:bb:cc:00:11:22",
 "nomos_events": ["evt_83HC"], "series": "reading:sensor.nas_cpu",
 "status": "open", "direction": "high", "peak_score": 6.2,
 "peak_time": "2026-12-09T11:55:00+00:00", "peak_observed": 91.0, "peak_expected": 34.5,
 "start_time": "2026-12-09T11:45:00+00:00", "end_time": null, "model": "baseline"}
```

`peak_score` is the largest departure from the forecast, in forecast standard
deviations ([Detection](detection.md)).

**The shared key.** Nomos's system identifier is the key the platform shares, so each
anomaly names one where Horae knows it, in `system`: the entity's own `nomos_system`
attribute, as a connector sends it, or else the first of the site's rules that
matches the entity (`HORAE_NOMOS_SYSTEMS`, or `nomos_systems` for a site in the
access file):

```
HORAE_NOMOS_SYSTEMS='entity:sensor.garage_*=sys_GARAGE;area:Kitchen=sys_KITCHEN;source:unifi=sys_NET'
```

A rule is `entity:GLOB` (the entity id), `source:NAME` (the connector that sent it),
`kind:KIND` or `area:NAME` (the entity's `area` attribute, any case), then `=` and a
Nomos system id. Where neither says, `system` is `null`: Horae does not know, and
does not guess. `site_system` is the system the site as a whole is
(`HORAE_NOMOS_SYSTEM`, or `nomos_system` in the access file), given beside it and
never in its place. `mac` is the entity's `mac` attribute, lowercased, by which a
reader can match a network host, or `null`.

**One event, not two.** `nomos_events` lists the `nomos_event` ids of the inventory
changes the [Nomos connector](connectors/nomos.md) sent for the same entity in the
`HORAE_PROPOSE_LOOKBACK` before the anomaly began, up to its peak. A reader that
also reads Nomos's `inventory-changes` can see by them that the anomaly may follow
a change it already has, and weigh the two as one. It is an empty list when there
were none, and `null` when the entity is not known.

## `agent-work`

What Horae's built-in LLM did, in the shape the platform's services share for their
agents (Pallas's
[AGENTS-CONVENTION.md](https://github.com/mikecb/pallas/blob/main/AGENTS-CONVENTION.md)).
Horae runs no agents of its own. Its LLM has no tools and is asked three things, and
each is a role here: `placing` (what a batch of unplaced series are), `causes` (what
may explain an anomaly) and `suggestion` (a person's idea written down as
hypotheses). The key is `{"kind": ..., "id": ...}`, and nothing is retired: a call
or what came of it is a fact that stays.

A `job` is one call:

```json
{"kind": "job", "id": "run_212", "role": "causes", "state": "completed",
 "backend": "anthropic", "model": "claude-opus-5-5",
 "prompt": "sha256:9f2c…", "queued_at": null,
 "started_at": "2026-12-09T11:58:02+00:00", "ended_at": "2026-12-09T11:58:31+00:00",
 "usage": {"requests": 1, "input_tokens": 5210, "output_tokens": 840,
           "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
 "cost_usd": null}
```

`prompt` is a digest of the role's instructions, so a reader can tell when they
changed. `usage` and `cost_usd` are what the provider reported: a count it did not
report is `null`, never 0, and a provider that reports nothing leaves `usage` null.
A call that failed is a job with state `failed`. A call the hourly limit refused was
never made and is not a job.

A `change` is one thing that came of a call:

```json
{"kind": "change", "id": "hyp_931", "role": "causes", "job": "run_212",
 "change": "hypothesis", "tier": "proposal", "state": "accepted",
 "opened_at": "2026-12-09T11:58:31+00:00", "decided_at": "2026-12-09T13:00:00Z",
 "decided_by": "service", "undone": null}
```

| `change` | Stands as |
|---|---|
| `hypothesis` | A proposal the tests decide: `open` while it is tested, `accepted` when supported, `rejected` when refuted, `expired` when stale. Decided by the `service`. |
| `role` | `auto` and `applied` when Horae placed the series on the proposal (`undone` turns true if a pack, the history or a person later placed it as something else). Otherwise a proposal: `open` while the history does not allow it, then `accepted` or `rejected` when something else placed the series, by a `person` or the `service`. |

The feed carries identifiers, times and counts, and no free text: no title, reason
or note. A series is named by a digest of its id (`role_` and sixteen hex digits),
because an id can hold a device's or a person's name. `decided_at` is when Horae
first published the decision, within a minute of it, since the store keeps only how
a hypothesis or a role stands now. `job` is `null` for what the LLM proposed before
calls were kept. `effective_at` is the latest of the record's own times.

Before it proposes again, each role is shown its last five decisions, newest
first, as `earlier_decisions` in its input: for `placing`, proposals that a pack, the
history or a person judged; for the other two, hypotheses the tests supported or
refuted. Words a person or the model wrote travel there under names beginning
`untrusted_`, and the instructions say they are data. They are the site's own: a
site's model is never shown another site's decisions.

## Who may read

Either of:

- **A Horae token with the `read` role.** It reads every feed of its site. Good for
  trying the feeds by hand.
- **A service client of the identity provider**, granted feeds by name. This is how
  Aletheia and the other systems read, with the same identity provider they already
  use (any OpenID Connect provider; Pocket ID is the one in use). Such a token is
  accepted on the feeds alone: the rest of Horae's API does not know it.

To grant a client, set the provider and name the client:

```sh
HORAE_OIDC_ISSUER=https://id.example.com
HORAE_FEED_READERS=aletheia=readings          # the default site: client=feed,feed;client=feed
```

or, for another site, in the [access file](access.md):

```json
{"feed_readers": [{"client": "aletheia-rental", "site": "rental", "feeds": ["readings"]}]}
```

A client reads one site. A token is accepted if the provider signed it with a key it
publishes, it has not expired, it names one client (`azp` or `client_id`) that is
granted the feed, and it acts for no person (no `act` claim, no verified `email`). It
must also be made out to Horae (`aud` holds `HORAE_OIDC_AUDIENCE`, when that is set),
or, as Pocket ID issues a client-credentials token, to the client itself with the
client as its subject (`client-<id>`, `<id>` or `<id>@clients`). A person signing in
at that client is not a service, and is refused.

## Reading it from Aletheia

Aletheia's worker follows the feed every 15 minutes once `ALETHEIA_HORAE_URL` is set,
as its own service client (`ALETHEIA_HORAE_CLIENT_ID` and
`ALETHEIA_HORAE_CLIENT_SECRET`). By hand:

```sh
aletheia ingest feed --url https://horae.example.com --source horae \
  --feed readings --client-env ALETHEIA_HORAE
```

Aletheia keeps the cursor by `--source`. The schedule reads one site, as `horae`; to
read another, add a task to Aletheia's schedule with its own client and `--source`. A reading changes
anything only once its indicator is registered there as measuring a condition, with
the indicator's identifier above as its source reference.

## What Horae takes from the platform

Horae reads no feed itself: its API is the only way in. Nomos's `inventory-changes`
(systems and devices added, removed and changed) comes in through the
[Nomos connector](connectors/nomos.md), as `change` events like any other connector's.

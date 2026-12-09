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

Each feed belongs to a site, like everything else in Horae. A reader is granted one
site's feeds and sees only those.

## The endpoints

```
GET /feeds/v1/{feed}/snapshot               every record, then a trailer
GET /feeds/v1/{feed}/snapshot?as_of=TIME    the records as they were at that time
GET /feeds/v1/{feed}/changes?after=CURSOR   every line after that cursor, in order
```

Each answers JSON Lines (`application/x-ndjson`). There are no other parameters.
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
  `{"feed": "readings", "v": 1, "trailer": true, "cursor": "1834", "count": 9}`, the
  cursor it is consistent with. Take a snapshot, then follow changes from there.
- **Absent is said.** Every field is on every line. A value Horae does not have is
  `null`: the anomaly counts while detection is off, or the standing of an objective
  it cannot evaluate.
- **Retired, not deleted.** When a record ends (an objective is removed or disabled),
  a line with `op: "retire"` repeats its last record. It stays in snapshots.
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
| `horae:{site}:objective.{id}.standing` | `level` | 0 ok, 1 at risk, 2 breached; `null` if unknown |
| `horae:{site}:objective.{id}.remaining_share` | `share` | For a service-level objective or a budget: the share of its allowance left, below 0 once overspent |

The site is in the indicator, so indicators from two sites, or two Horae instances
with differently named sites, do not collide in a reader. An objective is named by
its id, which survives a rename; its name is in `name`.

Horae works the readings out every minute, after it refreshes the objectives, and
records a line only for a reading whose value changed. `at` is when the value was
worked out.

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

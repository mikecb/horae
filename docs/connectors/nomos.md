# Nomos connector

Nomos is the platform's inventory: which systems exist, who owns them, and which
devices and resources belong to each. Its `inventory-changes` feed says when any of
that changes. This connector follows the feed and sends each change to Horae as a
`change` event, so that when an anomaly opens, Horae's search for what changed before
it ([Hypotheses](../hypotheses.md)) finds "laptop joined the office network" or "the NAS
system's criticality changed" beside the deploys and setpoint changes it already sees.

It also follows Nomos's `structure` feed, which says what rests on what, and declares
it to Horae as entities and relations. That is what lets Horae see one switch, host
or supplier behind many anomalies ([grouping](../grouping.md)).

It keeps [the connector contract](README.md), and this page holds only what is
particular to Nomos. It is built, in the [connector kit](../../kit/README.md) as
`horae-nomos`, and tested against a real Horae and Nomos feeds served in the test.
Following the structure feed has not been run against a live Nomos.

## What it sends

One `change` event per event in the feed, with `source` `nomos`, the time Nomos gives
for it, and a short message:

| Nomos event | Message | Entity |
|---|---|---|
| `system.confirmed`, `system.retired` | `system sys_… confirmed in Nomos` | `nomos:sys_…` |
| `system.owner_changed`, `system.attribute_changed`, `system.composition_changed`, `system.operator_evidence_changed` | what changed | `nomos:sys_…` |
| `asset.added`, `asset.removed` | `laptop joined sys_…` | the Horae entity with the same `mac` attribute (the device, where several share it), else `nomos:sys_…` |
| anything else | the type and the system | `nomos:sys_…` |

Each event's attributes carry `nomos_event`, `nomos_type`, `nomos_system`, and for an
asset `nomos_item` and `mac`. The members a system already had when Nomos confirmed it
(`initial`) were not changed then, and are not sent. Nomos's `asset.*` events are what
UniFi and the other collectors in Nomos see join and leave a system; per the decision
that Nomos owns that inventory, this is how Horae learns of it.

The first read takes Nomos's snapshot, the last ninety days of events, and sends it to
`POST /v1/backfill`, so old changes raise no live alert. After that it reads the changes
after the cursor it keeps, every five minutes, and sends them as live events. Changes
come a page at a time; it asks again while Nomos's trailer says `more`, and refuses a
page without its trailer as cut short. The cursor is written to a small file after
each page, only once Horae has stored what it covers; Horae skips an
event it already has, so a crash in between sends a few twice and stores them once.

## What it declares

One relation per relationship in Nomos's `structure` feed, with `source` `nomos`:

| Nomos says | Horae is told |
|---|---|
| `runs_on`, `part_of`, `connects_to`, `depends_on`, resting on the object | the same predicate, subject to object |
| `contains`, resting on the subject | `contains` |
| a relationship where neither end rests on the other (two switches that each connect to the other) | `peer_of`, which Horae keeps and does not read as dependence |
| a relationship that has ended | the relation is deleted |

Each end is the Horae entity that carries the same `mac` attribute, where there is
one; that entity is left as its own connector declared it. A device's sensors often
carry its MAC as well, so where several entities share one, the device is the one
used. Any other end is declared
as an entity of this connector's, `nomos:<item>`, with the item's class as its kind,
its label as its name, and `nomos_item`, `nomos_type`, `mac` and `nomos_system` in its
attributes. So a Home Assistant device and the switch Nomos says it connects through
end up joined, and every sensor on the device rests on the switch.

The first read takes the snapshot and later reads the changes after its cursor. What
each relationship was declared as is kept in the state file beside the cursor, so that
the relation taken away when one ends is the one that was declared.

Limits:

- A signal with no MAC address on its device is not joined to anything in Nomos.
- An end is matched when its relationship is read. A device Horae learns of later is
  matched the next time Nomos says something of that relationship.
- An entity of the connector's own is left in place when its last relation ends.
- A Nomos that does not grant the feed to this reader, or does not serve it, is
  logged and the changes go on as before. `HORAE_NOMOS_STRUCTURE=off` does not ask.
- Nomos publishes a connection only once it has held for an hour, and ends it an hour
  after it has gone.

## Running it

```sh
pip install "horae-kit @ git+https://github.com/mikecb/horae#subdirectory=kit"
HORAE_URL=http://nas:8750 HORAE_TOKEN=… \
NOMOS_URL=https://nomos.example.internal \
NOMOS_OIDC_ISSUER=https://id.example.com NOMOS_CLIENT_ID=horae NOMOS_CLIENT_SECRET=… \
HORAE_NOMOS_STATE=/data/horae-nomos.json \
horae-nomos
```

| Setting | Meaning |
|---|---|
| `HORAE_URL`, `HORAE_TOKEN` | Horae, and a token of its own with `ingest`, and `read` to match devices by MAC (without `read` every event is on `nomos:sys_…`). The token fixes the site. |
| `NOMOS_URL` | Where Nomos serves its feeds (`nomos serve-feeds`). |
| `NOMOS_OIDC_ISSUER`, `NOMOS_CLIENT_ID`, `NOMOS_CLIENT_SECRET` | A service client of the identity provider (Pocket ID) for the connector, granted in Nomos's `NOMOS_FEED_READERS` as `<client id>=inventory-changes,structure`. |
| `NOMOS_TOKEN` | A static bearer token instead, for development. |
| `HORAE_NOMOS_STATE` | The file keeping the cursors, and what was declared. Keep it on a volume. |
| `HORAE_NOMOS_STRUCTURE` | `off` to leave the structure feed unread (default `on`). |
| `HORAE_NOMOS_TYPES` | Comma-separated patterns of the event types to send (default `*`). |
| `HORAE_NOMOS_INTERVAL` | Seconds between reads (default 300). |

`horae-nomos --once` reads once, prints what it did and stops. One connector serves one
site, the one its Horae token names; for a second site, run a second one with that
site's token and its own state file.

It registers as `nomos`, playing `changes` and `topology`, with no capabilities: it never asks Nomos
to change anything, and Nomos's feeds take no writes.

# Grouping

How Horae tells that anomalies which began together are one event, and which part of the system the event belongs to. Back to the [README](../README.md).

This is the first piece of step 4 of the ecosystem model ([design](../design.md),
4.10). A fault in one thing often shows on every signal that rests on it: a hub goes
down and twenty sensors behind it turn odd, a room is aired and everything in it moves.
Until now each of those opened its own question, and the cause each one found was one
of the others.

It is a report. It opens no question and closes none.

## What is worked out

Each series sits under the parts it rests on. Horae reads them from what connectors
declared:

| Part | From |
|---|---|
| The device, the room, the thing that collects it, and so on upward | The [relations](connectors/README.md#declaring-entities) connectors send, followed by what each predicate means |
| `source:<name>` | The connector that sends the entity's readings. One that sends nine in ten of the site's series is the site, and is not named |
| `site` | Everything |

Anomalies that begin within thirty minutes of each other are looked at together. For
every part that has three or more series among them, Horae asks how likely that many
would be if each series were acting alone, from each one's own record:

- **Its usual rate.** How often the series has begun an anomaly over the history
  window. A series with a clean record is unlikely to begin one, not incapable of it.
- **Its habit at that hour.** The share of other days on which it began one at that
  hour. A household waking up moves the same signals every morning, and that is not
  news on the twenty-eighth morning.

If the chance is under one in a million, the anomalies under that part are a group.
Where several parts qualify, the group belongs to the one under which the burst is
least likely to be chance: twelve sensors across a room are a matter for the room, not
for the one device that happens to hold four of them.

## Reading it

`GET /v1/groups` covers the last day, or the range given by `since` and `until`.

```json
{"anomalies": 143, "grouped": 31, "questions_if_grouped": 115, "relations_not_read": 0,
 "groups": [{"part": "device.4a1d7dad", "part_kind": "device", "part_name": "Basement hub",
             "start_time": "2026-12-29T13:10:00+00:00", "end_time": "2026-12-29T13:25:00+00:00",
             "series": 9, "series_under_part": 15, "expected": 0.07, "chance": 2.1e-16,
             "others_at_the_time": 2, "anomalies": [{"id": 4411, "series": "reading:sensor.basement_door"}]}]}
```

- `series` of `series_under_part` began an anomaly, where their records made
  `expected` likely. `chance` is how often that many or more would happen were each
  acting alone. It is not the probability that the part is at fault.
- `others_at_the_time` counts series outside the part that began one in the same
  window. Many of them means the event may be wider than the part named.
- A group on `site` or on a `source:` says many unrelated things moved at once. Look
  first at what they all share: the connector, the network, power, or Horae itself
  (a restart, or a change of forecaster).
- `questions_if_grouped` is what a person would face with one question a group and
  one for each anomaly left over.
- `relations_not_read` counts relations whose predicate Horae does not read as
  dependence (see the [contract](connectors/README.md#declaring-entities)).

Agents read it with the `list_groups` tool ([agents](agents.md)).

## How well it works

Measured on a synthetic estate of 300 series under 60 devices, 12 rooms and 6
integrations, opening about 100 anomalies a day between them by themselves:

| | Result |
|---|---|
| A burst planted under a device (5 of 5 series), a room (12 of 25), an integration (20 of 50) and the site (60 of 300) | 196 of 200 found as one group on the part it was planted under |
| Groups found when every series acts alone | None in 560 days |

On the first deployment's own record (2,132 anomalies over two weeks, read
2026-12-30, with the structure Home Assistant declares) it put 441 of them into 31
groups: 16 on a device, 9 on an integration, 2 on a room and 4 across the site. That
is 1,722 questions in place of 2,132. It took half a second.

## Limits

- Things that move several signals when they are used look like groups. On the first
  deployment a car and a download client each formed six: driving and downloading,
  at no fixed hour. They are one event each, and not a fault.
- An event wider than any one part can come out as two groups side by side, each
  counting the other in `others_at_the_time`.
- A group on an integration says the signals arrive the same way, which is a cause
  when the integration or the service behind it fails, and only a label otherwise.

- It knows only the structure it was told. The Home Assistant connector declares
  devices, rooms and integrations. The [Nomos connector](connectors/nomos.md)
  declares what Nomos's structure feed says a device runs on, connects through or
  depends on, and joins it to Home Assistant's devices by MAC address. That has not
  been run against a live Nomos, so on the first deployment the structure is still
  Home Assistant's alone.
- A part needs three series beginning an anomaly together. A device with two sensors
  never forms a group of its own.
- The record it judges by includes earlier bursts, which makes a series look busier
  than it is alone. That errs toward grouping less.
- With under a day of anomalies on record it treats the record as a day long, and
  groups little.
- It groups anomalies only. Series that have gone [silent](heartbeats.md) together are
  not grouped yet.

## Not built yet

Opening one question for a group in place of one for each anomaly, giving a cause on
the group's part a larger prior, grouping silences, and tying a signal that has no
MAC address to a Nomos item.

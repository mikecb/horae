# Connectors

A connector links Horae to one system: Home Assistant, a network controller, a code
host, a cloud account. It runs outside Horae, holds that system's credentials, and
talks to Horae only through the HTTP API. Horae holds no credentials and never reaches
into the system itself.

This page is the contract every connector keeps. The pages beside it say what is
particular to one system:

- [Home Assistant](home-assistant.md)
- [UniFi Protect](unifi-protect.md)
- [UniFi Network](unifi-network.md)
- [Nomos](nomos.md), the platform's inventory: systems and devices added, removed and changed

`GET /v1/contract` returns the parts, entity kinds and operations below as data, and
`/v1/openapi.json` is authoritative for every payload. Where this page disagrees with
the server, correct this page.

## Three things, kept apart

| | One per | Holds |
|---|---|---|
| **Connector** | system | A client for that system's API, and its credentials. |
| **Domain pack** | domain: physical, reliability, security | The vocabulary: kinds of entity, levers, and the operation each lever needs. Names no vendor. |
| **Contract** | Horae | The event shape, the entity kinds, the operations, and the action loop. |

A connector maps its system onto a pack's vocabulary. Adding a system is a mapping,
not a change to Horae.

## The parts a connector can play

A connector plays any of four parts and says which when it registers.

| Part | What it does | Role its token needs |
|---|---|---|
| `events` | Sends readings, states and log lines. | `ingest` |
| `topology` | Declares entities and how they are related. | `ingest` |
| `changes` | Reports deliberate changes: deploys, updates, restarts. | `ingest` |
| `actions` | Carries out approved actions and reports the result. | `execute` |

Give each connector its own token ([access](../access.md)). The token's name is the
connector's name in the audit log, and the token fixes the site, so a connector never
names one.

## Registering

At start, and every five minutes after, a connector says what it is:

```json
POST /v1/connectors
{"system": "home_assistant", "version": "0.3.0",
 "parts": ["events", "topology", "changes", "actions"],
 "capabilities": [{"operation": "set_state", "entities": ["fan.attic", "switch.*"]}]}
```

- `capabilities` lists the operations it can carry out and the entities, by id or
  pattern, it is willing to carry them out on. List only what its own allow-list
  permits. Listing any needs the `execute` role.
- Registering again is the heartbeat. A connector not heard from for fifteen minutes
  is treated as gone.
- A recommendation is marked `executable`, and can be approved, only while a connector
  in touch has registered the operation its lever needs for that entity. An action can
  be claimed only by a connector that registered for it.

`GET /v1/connectors` lists them with `online`; `GET /v1/health` gives the same in brief.

## Sending events

`POST /v1/events`, at most 10,000 events a request.

```json
{"events": [
  {"time": "2026-11-29T14:03:11.482Z", "source": "home_assistant",
   "entity": "sensor.living_room_temperature", "value": 21.4, "unit": "°C"},
  {"time": "2026-11-29T14:03:12.105Z", "source": "home_assistant",
   "entity": "climate.main", "state": "heat", "attributes": {"hvac_action": "heating"}},
  {"time": "2026-11-29T14:05:00Z", "source": "github", "entity": "svc.api",
   "kind": "change", "message": "deployed 4f2a91c"}
]}
```

- A number goes in `value` (a *reading*), a named state in `state`, text in `message`
  with `severity` (a *log*). A deliberate change is `"kind": "change"` with a `message`.
- Batch: flush every few seconds or when the batch fills.
- On failure keep the events and retry with backoff. Bound the buffer, drop the oldest
  first, and count what was dropped where the user can see it.
- An event identical to one already stored is skipped, so resending is safe.
- Send "unavailable" and "unknown" as states. A gap is evidence.

History goes to `POST /v1/backfill`: the same payload plus `resolution` (`state` for
full detail, `statistics` for summaries), oldest first, in chunks. Back-filled events
raise no live alerts. Repeats are skipped, so a back-fill can resume with an overlap.

Years of history go to `POST /v1/summaries` instead, if the system keeps hourly
summaries of its readings: one row per series and UTC hour, with `mean` and, where
known, `min`, `max` and `count`. They fill Horae's hourly tier where it has no raw
events, and sending an hour again replaces it. See [Long history](../history.md).

When the system renames an entity, send `POST /v1/aliases` with `old` and `new`, so
its history follows it. Send it before events under the new name where you can;
either way, history from both ends up under the new id.

## Declaring entities

`POST /v1/entities` and `POST /v1/relations`, at start and when they change. Posting
one again replaces it.

```json
{"entities": [{"id": "climate.main", "kind": "thermostat", "name": "Main thermostat",
               "source": "home_assistant",
               "attributes": {"area": "Hallway", "mac": "aa:bb:cc:dd:ee:ff"}}]}
{"relations": [{"subject": "climate.main", "predicate": "located_in",
                "object": "area.hallway", "source": "home_assistant"}]}
```

A relation's `predicate` says what the subject is to the object, and Horae reads
these as what rests on what ([grouping](../grouping.md)):

| Predicate | The subject | Rests on |
|---|---|---|
| `part_of`, `located_in`, `provided_by`, `connects_to`, `runs_on`, `depends_on`, `member_of` | a sensor, a device, a client | the object: its device, its room, what collects it, what it connects through |
| `contains`, `feeds`, `serves`, `owns` | a room, a pump, a server | nothing: the object rests on the subject |

Any other predicate is kept and shown, and is not read as dependence. Say what a
thing connects through and what it needs to work wherever the system knows it: that
is what lets Horae see one cause behind many anomalies.

Two attributes travel further: `mac` and `nomos_system` (the Nomos system the thing
belongs to, where the connector knows it) are carried on each of the entity's
anomalies in the [feeds](../feeds.md), so the platform's other systems can attach
them. Send `mac` for anything on the network.

`kind` is how a connector says what a thing is in a pack's terms, and it is what makes
a lever apply to an entity whose id says nothing. The kinds today:

| Pack | Kind | Meaning |
|---|---|---|
| physical | `opening` | A door, window or cover that is open or closed. |
| physical | `switch` | A device that is on or off: a switch, fan, light or toggle. |
| physical | `thermostat` | A controller with modes and a setpoint. |
| physical | `sensor` | Something that only reports. |
| reliability | `service` | Something that serves requests. |
| reliability | `host` | A machine or device on the network. |
| reliability | `change` | A deploy, update or configuration change. |
| security | `motion` | A sensor that reports movement or presence in a space. |
| security | `camera` | A camera, including what it recognises. |
| security | `doorbell` | A doorbell, and the rings it reports. |
| security | `lock` | A lock that is locked or unlocked. |
| security | `siren` | A siren or alarm sounder that is on or off. |
| security | `tamper` | A report that a device was opened, moved or covered. |
| security | `leak` | A sensor that reports water where it should not be. |
| security | `network` | A network or segment: a VLAN, a wireless network. |
| security | `account` | A login that can administer or reach the system. |
| security | `policy` | A rule that allows, blocks or inspects traffic. |

A thing has one kind. Packs are vocabularies, not silos: a door contact is an
`opening` whether the question is about heating or about who came in. A declared kind
outranks what an id looks like, so a motion sensor named after a door is still a motion
sensor. Any other kind is stored and shown but matches no lever. Include network identifiers
(MAC and IP address) where known: they let Horae join one system's device to another's.

## Operations

An action asks for one operation. Every operation Horae plans has an undo, because
Horae asks for nothing it could not put back.

| Operation | Parameters | Undone by |
|---|---|---|
| `set_state` | `entity`, `state` | The same, with the state it had before. |
| `set_value` | `entity`, `value` | The same, with the value it had before. |
| `scale` | `entity`, `replicas` | The same, with the count it had before. |
| `isolate` | `entity` | `release` |
| `release` | `entity` | `isolate` |
| `revert_change` | `entity`, `change` | `reapply_change` |
| `reapply_change` | `entity`, `change` | `revert_change` |
| `restart` | `entity` | Nothing, so Horae never plans it. |

```json
{"operation": "set_state", "entity": "fan.attic", "state": "on"}
```

A connector may register any of these. Today the built-in packs declare levers only
for `set_state`, so that is the only one Horae asks for; the rest are in the contract
so that a pack can add a lever without the contract changing.

## Carrying out actions

Horae only asks. The connector decides whether to do it, does it, and reports. Horae
must be running with `HORAE_ACTIONS=approve`, and a person must have approved the plan.

Poll `GET /v1/actions?due=true` about every 30 seconds, and at once on an `action.due`
event from the stream. For each action:

1. Check it against the connector's **own allow-list**. Nothing is allowed by default,
   the list lives with the connector, and it is checked every time: what was
   registered and what Horae's levers declare are filters, not a substitute.
2. `POST /v1/actions/{id}/claim`. A 409 means another client took it or it is no
   longer due; skip it. Claim even an action that will be refused, so it is answered
   instead of left to time out.
3. Read the target's current state, then carry out the operation.
4. `POST /v1/actions/{id}/result` with `outcome` (`succeeded`, `failed` or `refused`),
   `previous_state` (what was read in step 3) and a `note` on failure or refusal.

An action must be claimed within ten minutes of becoming due and reported within ten
minutes of being claimed, or Horae treats it as failed and ends the plan.

Action kinds are `test`, `remedy`, `schedule`, `restore` and `rollback`. Carry out `restore` and
`rollback` whenever the allow-list permits, even while Horae is halted: they put
things back as they were.

## Showing what Horae concludes

A connector that also presents results subscribes to `GET /v1/stream`
([the event stream](../stream.md)) and keeps a slow poll underneath it. Two rules hold
for every one of them:

- A hypothesis whose `basis` is `observational` is *associated with* the effect, never
  said to cause it. Present nothing as established unless its `status` is `supported`.
- A recommendation's `effects` are per objective, in that objective's own units. Show
  them as a list. Do not add them up or convert them.

Approving needs the `approve` role, which is for a person. Show the whole plan before
they approve it.

## The connector kit

[`kit/`](../../kit/) is a small Python library, `horae-kit`, holding what every
connector needs, so a new one is mostly mapping. It depends only on `httpx`.

| Piece | Does |
|---|---|
| `HoraeClient` | The API calls a connector makes, and the stream. |
| `Forwarder` | Batching, retry with backoff, a bounded buffer, a count of drops. |
| `HoraeClient.backfill` | History in chunks. |
| `ActionLoop` | The loop above: allow-list, claim, carry out, report, woken by the stream. |
| `Connector` | Registration and heartbeat, with the others, in one object. |
| `reading`, `state`, `log`, `change` | Events in the right shape. |

```python
connector = Connector(horae, system="my_system", version="0.1")


@connector.can("set_state", entities=["switch.*"], allowed=lambda action: action["entity"] in my_list)
async def set_state(operation):
    before = await my_system.read(operation["entity"])
    await my_system.switch(operation["entity"], operation["state"])
    return before  # reported as previous_state


connector.send(reading("sensor.power", 412.0, source="my_system"))
await connector.run()
```

A connector that cannot use the kit, because it is not in Python or lives inside
another program's event loop as the Home Assistant integration does, keeps this
contract directly. The kit is a convenience, not the contract.

## Adding a connector

1. Decide which parts it plays and get a token with the roles for them.
2. Map the system's things onto entity kinds, and its data onto events.
3. If it acts: write a handler per operation that returns the value before, and an
   allow-list that starts empty.
4. Register, forward, and run the action loop.
5. If the system brings a kind of thing or a lever no pack has, add it to the pack,
   not to the connector.

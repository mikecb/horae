# UniFi Protect connector: build brief

UniFi Protect brings physical security into Horae: who and what is on the premises,
and the devices that watch it. It is a connector like any other and keeps
[the connector contract](README.md). This page holds only what is particular to
Protect. Nothing here is built in this repository, and nothing in it has been run
against a real controller: check every device and field name against the controller
before relying on it.

Protect's things map onto two packs. A door contact is an `opening`, which the
physical pack already knows, because an open door matters to heating as much as to
security. The rest are the security pack's kinds.

## Two ways in

- **Through Home Assistant.** If the Protect integration is already set up there, the
  [Home Assistant connector](home-assistant.md) forwards its entities like any others.
  It only has to declare the kinds below. This needs no new credentials and is the
  place to start.
- **Directly.** A small service built on the [connector kit](README.md#the-connector-kit)
  that holds a read-only Protect API key, listens to the controller's event stream, and
  forwards. Worth it when Home Assistant is not in the picture, or when detail it drops
  is wanted, such as which camera zone or what kind of thing was recognised.

Either way, give the connector a token with `ingest` only. It plays the `events`,
`topology` and `changes` parts and registers no capabilities: nothing in the security
pack is set by a client.

## Mapping

| Protect | Horae |
|---|---|
| Sensor, door or window contact | entity kind `opening`; `state` `open` / `closed` |
| Sensor, motion; camera motion | kind `motion`; `state` `detected` / `clear` |
| Camera | kind `camera`; `state` for connected / disconnected and recording |
| Camera recognition: person, vehicle, package, animal | an entity per camera and type, kind `camera`; `state` `detected` / `clear`, with zone and confidence as attributes |
| Doorbell ring | kind `doorbell`; an event with `message` "ring" |
| Door lock | kind `lock`; `state` `locked` / `unlocked` |
| Siren, alarm sounder | kind `siren`; `state` `on` / `off` |
| Sensor, water leak | kind `leak`; `state` `wet` / `dry` |
| Tamper, case opened, device moved | kind `tamper`; `state` `tampered` / `clear` |
| Sensor temperature, humidity, light level | kind `sensor`; `value` with `unit` |
| Battery level, signal strength | kind `sensor`; `value`. A device going quiet is evidence too |
| Device offline or back | `state` `unavailable`, then its real state |
| Firmware update, adoption, settings change, arming or disarming | `"kind": "change"` with a `message` |

Declare each device once as an entity with its kind, name, model and MAC address, and
a `located_in` relation to its area. The MAC address lets Horae join a camera to the
network client UniFi reports for it, so that a camera dropping off the network and a
switch port flapping are seen as one story.

Do not send video, snapshots or thumbnails. Horae has no use for them and they are
the most sensitive thing Protect holds. Do not send names of recognised people or
licence plates either: send that something was recognised, not who.

## What it makes possible

- **Occupancy.** Motion and door sensors are the signals a comfort objective's `when`
  names, so heating is planned for when someone is there. It is only as fine as the
  sensing: rooms that cannot be told apart are treated alike.
- **Questions across domains.** "The hallway is cold when the back door is open" and
  "the camera goes offline when the access point restarts" are ordinary hypotheses,
  tested like any other.
- **Deliberate tests.** A security claim is tested by doing the thing on purpose. The
  pack's `walk_test` lever recommends walking a sensor's coverage for set stretches
  and staying out for others; report each with `POST /v1/interventions`. That is what
  turns "this sensor seems to fire when someone is in the hall" into something tested.
  Say beforehand that it is a test, so nobody acts on the alerts.

## Care with this data

- Security readings can be shaped by someone who wants to be missed. A sensor that is
  silent is not proof that nothing happened: send `unavailable`, low battery and tamper
  reports, and treat them as findings.
- A recommendation here is never carried out by a client. Locking, unlocking and
  sounding a siren are declared as things a person does by hand, because a plan that
  unlocks a door is not one to automate.

## Done when

- Selected devices appear as entities with the kinds above, and their events reach
  Horae within seconds and survive an hour's outage.
- No image, clip, face or plate leaves the controller.
- A walk test of one motion sensor, reported as an intervention, changes the basis of
  its hypothesis to interventional.

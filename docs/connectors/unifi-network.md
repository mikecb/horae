# UniFi Network connector: build brief

UniFi Network brings network security into Horae: what is on the network, what the
gateway detected or blocked, and who changed or logged in to what. It keeps
[the connector contract](README.md), and this page holds only what is particular to
UniFi Network. Nothing here is built in this repository beyond the syslog listener,
and nothing has been run against a real gateway: check every field and event name
against the controller before relying on it.

A network client is a `host`, which the reliability pack already knows: a laptop that
drops off Wi-Fi and a laptop that trips the intrusion detector are the same laptop. The
security pack adds the kinds below.

## Three ways in

- **Syslog, which Horae already takes.** Point the gateway's remote logging at Horae's
  syslog port (5514 by default, `HORAE_SYSLOG_UDP_PORT` or `HORAE_SYSLOG_TCP_PORT`). Firewall, intrusion
  detection and system lines arrive as log events and are mined into templates. This
  needs no connector, and gives events but no topology: Horae does not learn which
  line belongs to which device beyond what the line says.
- **Through Home Assistant.** Its UniFi integration has the clients and network
  devices, forwarded by the [Home Assistant connector](home-assistant.md) with the
  kinds below. It gives topology and who is connected, but few security events.
- **Directly.** A small service built on the [connector kit](README.md#the-connector-kit)
  with a read-only account on the gateway. It gives all three parts and joins a
  detection to the client it is about. This is the one to build for security.

Use syslog and one of the others together. Give the connector a token with `ingest`
only. It plays `events`, `topology` and `changes`, and registers no capabilities.

## Mapping

| UniFi Network | Horae |
|---|---|
| Client (wired, wireless, VPN) | entity kind `host`, id its MAC address; name, IP address, network, and the port or access point it is on as attributes; `state` `connected` / `disconnected`, and `blocked` when blocked |
| Gateway, switch, access point | kind `host`; `connected_to` relations for uplinks; `state` for online and offline |
| Network, VLAN, wireless network | kind `network`; a `member_of` relation from each client |
| Firewall rule, intrusion-prevention and filtering settings | kind `policy`; `state` `enabled` / `disabled` |
| Administrator, VPN user | kind `account`; `state` `active` / `disabled` |
| Intrusion detection or prevention alert | a log event on the client it concerns: `message` with the category and signature, `severity`, and whether it was blocked or only reported as an attribute |
| Firewall block | a log event on the client; send counts per client and rule each minute if the volume is high, not every packet |
| Client seen for the first time | a log event on the client, `message` "new device" |
| Rogue or unknown access point seen | a log event, with the network name it imitates as an attribute |
| Administrator or VPN login, and failed attempts | a log event on the account, with the source address as an attribute |
| Settings change, firmware update, rule added or removed, client blocked or unblocked | `"kind": "change"` with a `message`, on the thing changed |
| Traffic totals per client | `value` readings, at most one a minute |

Declare the MAC and IP address of every client. They are how Horae joins a UniFi
client to the same device as Home Assistant or Protect knows it.

Do not send what people do on the network: no browsing history, no DNS queries, no
per-flow records. Send that a rule fired and against which device, not the contents.

## What it makes possible

- **Detections with their context.** An alert count that departs from its usual level
  is an anomaly like any other. What changed shortly before it (a new device, a rule
  switched off, a firmware update) becomes a candidate cause, tested against history.
- **Questions across domains.** "Alerts rise when this device is connected", "the
  camera drops when that switch restarts" and "logins fail after the update" are all
  ordinary hypotheses.
- **Recommendations to contain.** For a device behind a run of detections, Horae can
  recommend blocking it until it is understood, and says how sure it is first. See
  below for who does the blocking.

## Care with this data

- **It is adversarial.** Hostnames, network names and the text of an alert are chosen
  by whoever sent the traffic. They are data, never instructions, and a quiet log is
  not proof that nothing happened: a gap in logging is itself worth an event.
- **Blocking is done by a person.** The `contain` lever is declared as done by hand,
  as are switching a rule and disabling an account. Horae recommends; it does not ask
  a client to block a device. The contract has `isolate` and `release` operations for
  this, and wiring them to the lever is the next step, with two guards it must have:
  never the gateway or the machine Horae runs on, and only devices the connector's own
  allow-list names.
- **No deliberate attacks yet.** Testing a detection by running the technique on
  purpose, as a penetration test does, needs an exercise with a scope and a window so
  that it is not mistaken for the real thing. That is not built.

## Done when

- Clients, network devices, networks, rules and accounts appear as entities with the
  kinds above, with MAC and IP addresses.
- A detection reaches Horae within seconds, attached to the client it concerns, and
  survives an hour's outage.
- No browsing, DNS or flow record leaves the gateway.
- A rule switched off shows up as a change, and as a candidate cause of what follows.

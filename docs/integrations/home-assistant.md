# Home Assistant integration: build brief

This is a brief for building the Horae integration for Home Assistant. The integration
lives in **its own repository**, not this one. Horae has no Home Assistant dependency,
and the integration has no Horae code: the two meet only at Horae's HTTP API.

If you are an agent asked to build the integration, read this file and `design.md`
(sections 4.1, 7, 8 and 10.1) first.

Status: every endpoint this brief relies on exists, and the payloads below match
them. The OpenAPI document Horae serves at `/v1/openapi.json` is authoritative; where
this file disagrees, correct this file.

## What the integration is for

1. **Send** Home Assistant data to Horae.
2. **Show** what Horae concludes inside Home Assistant.
3. **Carry out** actions Horae requests, once Horae reaches that stage.

## Shape

- A custom integration (`custom_components/horae`), installable through HACS.
- Set up through the UI with a config flow. No YAML configuration.
- Local push. All calls are asynchronous and use Home Assistant's shared HTTP session.
- One config entry per Horae server.

## Access

The integration's token needs the roles `read`, `ingest` and `propose`. Add `execute`
if it will carry out actions, and `approve` if the user will approve plans and decide
on recommendations from Home Assistant. A token set in `HORAE_TOKENS` has all of them.
`GET /v1/whoami` reports the token's name, site and roles; use it to hide controls the
token cannot use, and treat a 403 as "this token lacks the role", not as a failure.

The token also fixes which site the integration talks to. One Home Assistant is one
site; nothing in the integration needs to name it.

## Configuration

Config flow asks for:

- Horae base URL.
- Bearer token.

It validates both by calling `GET /v1/health`.

Options flow lets the user choose:

- Which entities to forward, by entity, area, domain or label.
- Whether to forward Home Assistant's own health events (see "System events").
- Whether to run a history back-fill, and how many days.

## 1. Sending data

### State changes

Listen for state changes on the selected entities and forward them to
`POST /v1/events`.

- Batch: flush every few seconds or when the batch is full.
- Buffer on failure and retry with backoff. Bound the buffer and drop oldest first;
  report drops as a diagnostic sensor.
- Send numeric states with `value` and everything else with `state`. Horae infers
  the kind (`reading` or `state`) from which is present.
- Include the attributes that carry meaning for the entity type. For `climate`
  entities this means current temperature, target temperature (and high/low targets),
  HVAC mode, HVAC action, fan mode and humidity.
- Treat `unavailable` and `unknown` as events in their own right. Horae uses gaps as
  evidence.

Event payload, at most 10,000 events per request:

```json
{
  "events": [
    {
      "time": "2026-11-29T14:03:11.482Z",
      "source": "home_assistant",
      "entity": "sensor.living_room_temperature",
      "value": 21.4,
      "unit": "°C",
      "attributes": {"device_class": "temperature"}
    },
    {
      "time": "2026-11-29T14:03:12.105Z",
      "source": "home_assistant",
      "entity": "climate.main",
      "state": "heat",
      "attributes": {"hvac_action": "heating", "temperature": 21.0, "current_temperature": 20.4}
    }
  ]
}
```

The response reports `accepted`, `stored` and `duplicates`. An event identical to one
already stored is skipped, so resending a batch after a failure is safe.

### Entities and topology

On setup and whenever the registries change, send the selected entities with their
device, area, integration and, where known, network identifiers (MAC and IP address)
to `POST /v1/entities` and `POST /v1/relations`. The network identifiers let Horae
join a Home Assistant device to a UniFi client.

```json
{"entities": [{"id": "climate.main", "kind": "Thermostat", "name": "Main thermostat",
               "source": "home_assistant",
               "attributes": {"area": "Hallway", "integration": "ecobee",
                              "mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.1.40"}}]}
```

```json
{"relations": [{"subject": "climate.main", "predicate": "located_in",
                "object": "area.hallway", "source": "home_assistant"}]}
```

Posting an entity or relation again replaces it.

Home Assistant does not know which HVAC unit serves which room. That mapping is
declared in Horae's HVAC domain pack, not here.

### System events

Forward, when enabled:

- Home Assistant start and stop.
- Core, OS, add-on and integration version changes.
- Config entry state changes: setup failures, retries, reloads.
- Error and warning entries from the system log.

Send log entries with `message` and `severity` (kind `log`), and updates, restarts
and reloads with `"kind": "change"` and a `message`.

These are the change events and failure signals for Horae's SRE domain.

### Back-fill

A service, `horae.backfill`, reads history from the recorder and sends it to
`POST /v1/backfill` in time-ordered chunks. The body is the event payload plus a
`resolution` field. Use full-resolution states where the recorder still has them
(`"resolution": "state"`) and long-term statistics for older periods
(`"resolution": "statistics"`). Repeats are skipped, so resuming may overlap. It must be resumable and must not block the event loop.

## 2. Showing Horae's conclusions

Subscribe to `GET /v1/stream`, a server-sent event stream, and reconnect with backoff
on failure. Keep polling about once a minute underneath it, so nothing depends on the
stream staying up.

- The first event on every connection is `hello`. Treat its arrival as "connected".
- Every other event is a notice that something changed, with ids in its JSON `data`:
  `anomaly.opened`, `anomaly.closed`, `rival_set.tested`, `recommendation.opened`,
  `recommendation.<status>`, `action.approved`, `action.due`, `action.<status>`,
  `actions.halted`, `actions.resumed`, `objective.<status>`. Refresh on any of them; new event names may be
  added, so do not fail on one you do not know.
- `resync` means events were dropped. Refresh everything.
- Events are not replayed after a reconnect, so refresh on `hello` too.
- Lines starting with `:` are keep-alives, sent every 15 seconds.
- On `action.due`, run the action loop at once instead of waiting for the next poll.

Expose:

- A binary sensor for whether Horae is reachable, with model backend status as
  attributes.
- A sensor for the count of open anomalies.
- A sensor for the leading hypothesis of each open rival set (`GET /v1/rival-sets?status=open`
  lists them with hypotheses most probable first), with its probability, status, rivals
  and latest evidence as attributes.
- Recommendations (`GET /v1/recommendations`, best first) as repair issues or
  persistent notifications. Show the title, reason, plan steps, effort and risk, with
  accept and reject, which call `POST /v1/recommendations/{id}/accept` and `/reject`.
- For an accepted *test*, a way to report each stretch the condition was held on or
  off: a service `horae.report_intervention` calling `POST /v1/interventions` with
  `hypothesis_id`, `since`, `until` and `held`. Then `POST /v1/recommendations/{id}/done`.
  Do not report stretches automatically from ordinary state changes: only a stretch a
  person chose to run as a test counts.
- A button or service (`horae.investigate`) that calls
  `POST /v1/anomalies/{id}/investigate` for an anomaly. Horae already does this by
  itself when a live anomaly opens, so this is for asking again.
- Each rival set's `notes`: remarks from the proposer that could not be made into a
  testable hypothesis. Show them as plain text, clearly apart from tested hypotheses.
- Objectives (`GET /v1/objectives`, highest-ranked first): a sensor per objective whose
  state is its `status.status` (`ok`, `at_risk`, `breached`, `unknown`), with the rest
  of `status` as attributes. For a service-level objective show the error budget left;
  for a budget, spent against cap and the projection. Creating and editing objectives
  can be left to Horae's API at first.
- Each anomaly's `importance` (`urgent`, `relevant`, `informational`). Notify by
  default only for `urgent`, and let the user widen that.
- Each recommendation's `effects`: what it would do to each objective, in that
  objective's own units. Show them as a list. Do not add them up or convert them.
- Home Assistant events (`horae_anomaly`, `horae_recommendation`) so users can build
  their own automations and notifications.

Wording must carry Horae's own distinction between "associated with" and "causes":
a hypothesis whose `basis` is `observational` is associated with the effect, never
said to cause it. Do not present a hypothesis as established unless its `status` is
`supported`.

## 3. Carrying out actions

Horae only asks. The integration decides whether to do it, does it, and reports.
This part is optional and off unless the user turns it on in the options flow; Horae
must also be running with `HORAE_ACTIONS=approve`.

Give the integration its own token, configured in Horae as `ha:<token>`, so the audit
log shows which actions it took.

### Approval

A recommendation with `executable: true` can be approved from Home Assistant. Show
the user the full plan before they approve: call nothing until they confirm, then
`POST /v1/recommendations/{id}/approve`. The reply lists every action with its time.
Offer `POST /v1/recommendations/{id}/cancel` while a plan is `approved`, and a
prominent stop control that calls `POST /v1/actions/halt`.

### The loop

Poll `GET /v1/actions?due=true` about every 30 seconds. For each action:

1. Check it against the user's allow-list (below). If it is not allowed, claim it and
   report `refused`. Do not leave it to time out.
2. `POST /v1/actions/{id}/claim`. A 409 means another client took it or it is no
   longer due; skip it.
3. Read the entity's current state, then carry out the operation.
4. `POST /v1/actions/{id}/result` with `outcome` (`succeeded`, `failed` or `refused`),
   `previous_state` (the state read in step 3) and a `note` on failure.

An action must be claimed within ten minutes of becoming due and reported within ten
minutes of being claimed, or Horae treats it as failed and ends the plan.

The only operation today:

```json
{"operation": "set_state", "entity": "fan.attic", "state": "on"}
```

Map it to the entity's own service: `turn_on` / `turn_off` for `switch`, `fan`,
`light` and `input_boolean`. Refuse any operation or domain not listed here.

Action kinds are `test`, `remedy`, `restore` and `rollback`. Always carry out
`restore` and `rollback` if the entity is on the allow-list, even while Horae is
halted: they put a device back as it was.

### Allow-list

The user chooses, per entity, which entities Horae may set. Nothing is allowed by
default. The allow-list lives in Home Assistant, not in Horae, and is checked on every
action: Horae's own lever declarations are a first filter, not a substitute.

## Out of scope

- Any analysis. The integration forwards and displays; Horae reasons.
- UniFi syslog. Horae receives that directly. UniFi entities that Home Assistant
  already has (network devices and clients, Protect door and motion sensors) are
  forwarded like any other selected entity, with no special handling.
- Dashboards beyond the entities above.

## Done when

- Config flow, options flow and diagnostics work, and credentials can be re-entered.
- Selected state changes reach Horae within a few seconds and survive a Horae outage
  of at least an hour without loss.
- A 90-day back-fill completes and can resume after a restart.
- Sensors and recommendations update from the stream.
- Tests run against a mocked Horae API using the standard Home Assistant custom
  component test tooling.

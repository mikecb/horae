# Home Assistant connector: build brief

The Horae integration for Home Assistant lives in its own repository,
[`horae-ha`](https://github.com/mikecb/horae-ha). Horae has no Home Assistant
dependency and the integration has no Horae code.

It is a connector like any other and keeps [the connector contract](README.md): the
event shape, registration, operations, the action loop and the wording rules are all
there. This page holds only what is particular to Home Assistant. It runs inside Home
Assistant's event loop with its shared HTTP session, so it follows the contract
directly and does not use the connector kit.

## Shape

- A custom integration (`custom_components/horae`), installable through HACS, set up
  through the UI. No YAML. One config entry per Horae server; one Home Assistant is one
  site.
- Config flow asks for the base URL and a bearer token and checks them with
  `GET /v1/whoami`. Use the roles it reports to hide controls the token cannot use.
- Options flow: which entities to forward (by entity, area, domain or label), whether
  to forward system events, back-fill and how many days, whether to carry out actions,
  and the allow-list of entities Horae may set. Nothing is allowed by default.
- Token roles: `read`, `ingest`, `propose`; `execute` to carry out actions; `approve`
  only if the user will approve plans from Home Assistant. Mark the token as fronting
  people ([access](../access.md#people)), and send every approving call (accept,
  reject, approve, cancel, halt, resume, rollback, objectives) with `X-Horae-Person`
  naming the Horae person who clicked: map each Home Assistant user to a person name
  in the options flow, and hide approving controls from a user with none. Without the
  header a fronting token gets 403 on those calls. `whoami` reports `fronts`.

## Registering

System `home_assistant`, the integration's version, parts `events`, `topology`,
`changes`, plus `actions` when the user has turned actions on. Capabilities:
`set_state` for exactly the entities on the allow-list. Register on setup, every five
minutes, and whenever the allow-list changes.

## Mapping

| Home Assistant | Horae |
|---|---|
| Numeric state | `value`, with `unit` |
| Any other state, including `unavailable` and `unknown` | `state` |
| `switch`, `fan`, `light`, `input_boolean` | entity kind `switch` |
| `cover`, and `binary_sensor` of class door, window, opening, garage door | kind `opening` |
| `binary_sensor` of class motion, occupancy or presence | kind `motion` |
| `binary_sensor` of class tamper; of class moisture | kind `tamper`; kind `leak` |
| `lock`; `siren`; `camera` and its detection sensors | kind `lock`; `siren`; `camera` |
| `device_tracker` from a network integration | kind `host`, with MAC and IP address |
| `climate` | kind `thermostat`; send current and target temperature, mode, action, fan mode and humidity as attributes |
| `sensor`, other `binary_sensor` | kind `sensor` |
| Device, area, integration, MAC and IP address | entity attributes; area as a `located_in` relation |
| Start and stop; core, OS, add-on and integration updates; config entry reloads | `"kind": "change"` |
| Errors and warnings from the system log; config entry setup failures | `message` with `severity` |

Home Assistant does not know which unit serves which room. That is declared in Horae.
UniFi entities Home Assistant already has are forwarded like any others, Protect's
included ([what Protect maps to](unifi-protect.md)); never forward camera images; UniFi syslog
goes to Horae directly.

## Back-fill

A service, `horae.backfill`, reads the recorder and sends time-ordered chunks: full
states where the recorder has them (`"resolution": "state"`), long-term statistics
before that (`"resolution": "statistics"`). It must be resumable and must not block
the event loop.

Long-term statistics older than that, for years if the recorder has them, go to
`POST /v1/summaries`: each hourly row of a measurement entity (`mean`, `min`, `max`)
as a summary of `reading:<entity>`, with `start` the hour's start in UTC. Meters,
which keep a running `sum` rather than a mean, are not sent this way. Horae keeps
these hours for `HORAE_KEEP_HOURLY_DAYS` and their days for longer, so send no
further back than that. It is safe to resend, so the service can resume.

When an entity is renamed in the entity registry (`entity_registry_updated` with
`action: update` and an `old_entity_id`), send `POST /v1/aliases` with the old and new
ids, so the entity keeps its history in Horae.

## What to show

- A binary sensor for whether Horae is reachable; a sensor counting open anomalies.
- A sensor for the leading hypothesis of each open rival set, with probability,
  status, basis, rivals and the set's `notes` as attributes. A set also carries
  `outcome` and `outcome_why`: how it ended or would end, or why it stays open
  ([settling](../settling.md)). With `HORAE_SETTLING=on` Horae closes sets itself
  and withdraws their recommendations.
- A sensor per objective whose state is its `status.status`, the rest as attributes.
- Recommendations as repair issues, with title, reason, plan steps, effort, risk and
  `effects`, and accept and reject. For one that is `executable`, approve, shown only
  with the `approve` role and only after the full plan; cancel while a plan runs; and
  a prominent stop that calls `POST /v1/actions/halt`.
- A recommendation of kind `schedule` ([planning](../planning.md)): list `plan.steps`
  (each change and when) and, if there is room, chart `plan.predicted` against
  `plan.if_left`. Approving one must send `{"start": plan.start}` of the plan shown;
  on a 409, fetch it again and show the new plan before asking again.
- A recommendation's `decider`, when present: the learned decision model's view. Show
  its probability beside the recommendation, and say it is the model's view, not
  Horae's choice, unless `decider.ranking` is true.
- Where Horae asks for another hypothesis (a recommendation of kind `investigate`),
  a way to propose one, shown only with the `propose` role: a condition on a Home
  Assistant entity's state, on any Horae series above or below a level
  (`GET /v1/series`), or on the calendar and the sun (`calendar`: months, weekdays,
  day length, sun up or down), posted to `POST /v1/rival-sets/{id}/hypotheses`; or an
  idea in words, posted to `POST /v1/rival-sets/{id}/suggestions`. Many causes are
  outside the home, so the calendar and words must not depend on an entity. Offer
  day length and the sun only when `calendar` in Horae's `GET /v1/health` allows them, and say that a seasonal cause is judged only after it has come round
  enough times.
- Services: `horae.investigate` (ask again about an anomaly) and
  `horae.report_intervention` (a stretch a person chose to hold as a test; never
  report stretches from ordinary state changes).
- Events `horae_anomaly` and `horae_recommendation` for the user's own automations.
  Notify by default only for anomalies whose `importance` is `urgent`.
- A diagnostic sensor for forwarded events dropped.

## Carrying out actions

`set_state` maps to the entity's own service: `turn_on` / `turn_off` for `switch`,
`fan`, `light` and `input_boolean`. Refuse every other operation and domain. Read the
entity's state before the call and report it as `previous_state`.

## Done when

- Config flow, options flow and diagnostics work, and credentials can be re-entered.
- Selected state changes reach Horae within seconds and survive an hour's outage.
- A 90-day back-fill completes and can resume after a restart.
- It registers, and a plan approved in Horae is carried out, refused off the
  allow-list, and restored on failure.
- Sensors and recommendations update from the stream.
- Tests run against a mocked Horae API with the standard custom-component tooling.

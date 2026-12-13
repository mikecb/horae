# Planning ahead

Recommending a schedule, not just a single action: when to run the heating over the
next twelve hours, say. Back to the [README](../README.md).

> **Frozen.** This part of Horae stays as built and gets no new work
> ([design 2.1](../design.md#21-purpose-and-scope-2026-12-12)).

Two things are involved, and they are kept apart.

- A **world model** predicts what the things you care about would do under a candidate
  schedule. It has no idea what is wanted.
- The **planner** searches schedules, asks the world model about each, and ranks the
  answers against your [objectives](deciding.md#objectives).

Nothing here acts by itself. A schedule is a recommendation, carried out only once you
approve it, through the same path as every other plan.

## Declaring a world model

Say what to predict, what drives it, and which levers a plan may use:

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  http://localhost:8750/v1/world-models -d '{
    "name": "Living room",
    "targets": ["reading:sensor.living_room_temperature", "reading:sensor.heating_power"],
    "drivers": ["reading:sensor.outdoor_temperature"],
    "levers": [{"entity": "switch.heater"}],
    "step_seconds": 900, "horizon_steps": 48
  }'
```

- **Targets** are the series to predict. Objectives on them are what the plan serves.
- **Drivers** affect the targets and cannot be set, such as the weather. Their own
  course over the horizon is forecast from their history.
- **Levers** are two-state devices a plan may switch. Each must be one a domain pack
  lets a client set; anything else is refused. `on` and `off` name its two states.
- `step_seconds` is the grain of the plan and `horizon_steps` how far it looks.
  `dwell_steps` (default 2) is the shortest a lever stays put.

The model is fitted at once from the site's own history (`history_days`, default 30),
again every day, and planned over at every step. It needs about a day of data in which
the levers were seen in both states. With `"plan": false` it only predicts when asked.

## What the model is, and how it is checked

The baseline predicts each target one step at a time as a linear response to its last
value, the drivers and the levers. For a room that is the usual thermal model: it
drifts towards the outdoor temperature and heating adds a fixed rise. It is fitted by
least squares in the core and every number in it can be read.

`GET /v1/world-models/{id}` returns a report. The model is fitted on the first three
quarters of the history and asked to predict the rest:

| In the report | Meaning |
|---|---|
| `rmse` | Its error over the horizon, per target. |
| `rmse_unchanged` | The error of assuming nothing changes. The model should be well under this. |
| `coverage_90` | How often the truth fell inside its 90% band. Should be near 0.9. |
| `overconfidence` | How many times larger its errors were than it said. Above 1, its bands are widened by that much from then on. |
| `fit` | What was learned: how fast each target relaxes, and what each lever adds per step. |

`POST /v1/world-models/{id}/predict` shows what the targets would do, with a 90% band,
if the levers were left alone or followed a schedule you give. It changes nothing.

## How a schedule is chosen

Schedules are ranked the way objectives always are: never added up, never converted
into one another.

1. No **limit** crossed. A step counts if its chance of being past the limit is over 1%.
2. Each **service-level objective** kept within what it may miss over the horizon. That
   is its share of the horizon, less if little of its allowance for the window is left.
3. The least **budget** used.
4. Among schedules level on all of those: fewer expected misses, then fewer switches.

So a room heading for freezing is heated whatever the energy budget says, and a room
in no danger is kept comfortable for the least energy, not at any cost. When leaving
things as they are is best, nothing is recommended.

With few choices every schedule is tried. With more, the planner searches and then
tries every single change to the best it found.

## Approving and carrying out

A plan shows up among the recommendations with `kind: "schedule"`. It lists each change
and when (`plan.steps`), what the targets are predicted to do with it and if left alone,
and the effect on each objective in that objective's own units.

Because it is planned again at every step, approving it means saying which plan you
looked at:

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  http://localhost:8750/v1/recommendations/12/approve -d '{"start": "<plan.start>"}'
```

A plan that has changed, or is more than two steps old, is refused. Once approved it is
fixed: each change becomes an action at its time, and the last action puts every lever
back as it was. Everything in [Actions](deciding.md#actions) applies: a connector must
have said it can, a failure or a cancel puts things back, and halt stops it.

When the horizon has passed, the plan gains `plan.realized`: how far the targets were
from what was predicted, and how often they fell inside the band.

## The learned model

With `"model": "jepa"` and a model server (`HORAE_WORLD_URL`, the same `horae worker`
that serves forecasts), a small JEPA is trained on the same history and put through
the same check. It is a learned model of the system's dynamics, and it is used on these
terms:

- **Per target, only where it is clearly better.** It takes over a target only if its
  error on held-out history is at least 5% below the baseline's. The report's `used`
  says which model predicts each target.
- **Never alone about a limit.** A plan made with it is put to the baseline too. If the
  baseline says the plan is worse for any limit than the baseline's own plan, the
  baseline's plan is used. A learned model is at its worst on schedules unlike any in
  its history, and a search finds exactly those.
- **The baseline stands in** if the model server cannot be reached.
- **The server keeps nothing it was not sent.** Training returns the weights, which
  are stored in the site's own store and sent with each request, so nothing learned at
  one site can reach another. To save rebuilding the model for every request while a
  plan is searched, it keeps the last few models built in memory, found by the weights
  themselves: only a caller that sends the same weights uses one, and a restart
  forgets them.

On synthetic buildings, which is all it has been tried on: where the building really is
linear, the JEPA never beat the baseline. On a building with a heat pump that weakens in
the cold and a wall that stores heat, it cut the error in room temperature by about
half to two thirds, and was worse on the power reading, so each model kept one target.
It also predicted poorly for long stretches with the heating off in the cold, which
its history rarely held. That is why limits are not left to it.

## Limits worth knowing

- Levers are on/off only. No setpoints, and at most four levers per model.
- An approved plan is not adjusted as it runs. A better one shows up as a new
  recommendation; cancel the old one to take it.
- The forecast of the drivers is taken as given. Its own uncertainty is not carried
  into the bands.
- An objective that applies only at certain times (`when`) is planned for as if it
  always applied.
- The check scores predictions under schedules like those in the history. It says
  little about schedules of a very different kind.
- Nothing here has run on a real building.

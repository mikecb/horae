# Deciding and acting

How Horae decides what to recommend, how objectives shape that, and how an approved plan is carried out. Back to the [README](../README.md).

## Recommendations

After every test of a rival set, Horae works out what is worth doing next and lists it
at `GET /v1/recommendations`, best first. There are three kinds:

- **test**: deliberately hold a cause's condition on and off, and see whether the
  effect follows. Each comes with the expected information in bits, the chance the
  test settles the matter, the effort and the risk.
- **remedy**: act on a supported cause, when the effect is in the direction of the
  anomaly that raised the question.
- **investigate**: look for more candidates, when "a cause that has not been
  proposed" is the leading explanation.

Each one says what it is about before anything else. The title names the effect
("Test whether Attic fan being on affects Living room power"), and the reason opens
with the anomaly that raised the question and when it began, or with the question
itself when no anomaly did.

`POST /v1/recommendations/{id}/accept`, `/reject` and `/done` record what you decided.
A rejected recommendation is not made again. Each recommendation keeps the
probability that justified it, so its track record can be judged later.

**Deliberate tests are how "associated" becomes "causes".** Watching cannot tell a
cause from something that merely travels with one, so Horae treats even a strongly
supported association as only 50% likely to be causal until it has been tested. To
run a test, hold the condition on and off for a few windows at times you choose
without regard to the effect, and report each stretch:

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "hypothesis_id": 3, "held": true,
  "since": "2026-11-29T14:00:00Z", "until": "2026-11-29T15:00:00Z"
}' http://localhost:8750/v1/interventions
```

Horae judges the test against predictions it had already made: if the condition is a
cause, the forced windows should look like the untouched windows of the same kind; if
not, forcing it should change nothing. Three forced windows are the minimum for a
verdict. A verdict overrides the observational status either way and marks the
hypothesis `interventional`. Undoing something without re-applying it, such as rolling
back an update, counts as a weaker *reversal* test.

**Horae cannot invent an action.** A test or remedy is only recommended if a domain
pack declares a *lever* matching the hypothesis's condition. The built-in packs cover
doors, windows, switches, fans, lights and thermostats (`physical`), undoing a
change (`reliability`), and walk-testing a motion sensor, locks, sirens, blocking a
device from the network, firewall rules and accounts (`security`, all by hand). A lever matches an entity by the kind its connector declared
for it, or failing that by the shape of its id. `GET /v1/levers` lists them, including
which a client may be asked to set. To add or replace packs, put JSON files shaped
like those in `src/horae/packs/` in a directory and set `HORAE_PACKS_DIR`.
A hypothesis about something no lever can set, such as a log line, gets no test.

## Objectives

An objective says what the site is trying to achieve. There are three kinds, each in
its own units. They are never converted into one another or added up.

| Kind | What it says | Example |
|---|---|---|
| `limit` | A series must never cross a bound. | No room below 32 °F. |
| `slo` | A condition holds for a target share of a rolling window. | The hall is between 68 and 72 °F for 95% of each week. |
| `budget` | A quantity summed over a day, week or month stays under a cap. | At most 900 kWh a month. |

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "name": "No freezing", "kind": "limit", "importance": "protect",
  "series": "reading:sensor.*_temperature", "min": 32
}' http://localhost:8750/v1/objectives

curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "name": "Hall comfort", "kind": "slo", "series": "reading:sensor.hall_temperature",
  "min": 68, "max": 72, "target": 0.95, "window_seconds": 604800,
  "when": [{"kind": "state", "entity": "binary_sensor.hall_occupied", "state": "on"}]
}' http://localhost:8750/v1/objectives

curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "name": "Heating energy", "kind": "budget", "series": "reading:sensor.hvac_power",
  "cap": 900, "period": "month", "rate": true, "scale": 0.001, "unit": "kWh"
}' http://localhost:8750/v1/objectives
```

`GET /v1/objectives` lists them highest-ranked first, each with its standing: `ok`,
`at_risk`, `breached` or `unknown`.

- **A limit** is at risk when its recent trend would reach the bound within six hours.
  A pattern in `series` covers many sensors and reports the worst.
- **A service-level objective** has an error budget: the share of the window it may
  miss. It is at risk when it is burning that budget faster than allowed over both
  the last hour and the last six, and breached when the budget is gone. `when` counts
  only times when one of the given conditions holds, such as a space being occupied.
  It can also be declared on a `signal`, for example an entity not being unavailable.
- **A budget** is at risk when spending at the current pace would pass the cap by the
  end of the period. Set `rate` for a series that is a rate, such as watts.

A gap in the data is unknown. It counts neither for nor against an objective.

### What objectives change

- **Anomalies are triaged.** Each anomaly reports the objectives on its series and an
  `importance`: `urgent` if one of them is at risk or breached, `relevant` if they are
  fine, `informational` if it touches none.
- **Recommendations are weighed against them.** Each recommendation lists its
  `effects`: what it is expected to do to every objective on the same series, in
  that objective's units.
- **Rank decides, not a sum.** Limits come first, then service-level objectives, then
  budgets. Service-level objectives are ordered most conservative first: by
  `importance` (`protect`, `available`, `comfort`, `efficiency`), then the stricter
  target, then whichever has less error budget left. `priority` overrides this.
- **A remedy that harms a higher-ranked objective is not offered.** Turning a heater
  off to help comfort is withheld if it would take the room below its limit.
- **Act now, or test first.** A cheap remedy for something in trouble is ranked
  first. If the objective is in no hurry, or the remedy takes effort, the test is
  ranked above it.
- **Tests spend error budget on purpose, within an allowance.** A test may use up to
  `test_share` of an objective's error budget (10% by default). No test is offered
  if it would put a limit at risk, if the objective is already at risk or has less
  than half its budget left, or if it would use more than is left of a budget.
- **A trade between equals is yours.** When a remedy helps one objective at the cost
  of another of the same rank, it says so and leaves the choice to you.

With no objectives declared, none of this applies and Horae behaves as before.

### Predicted against realized

Each remedy marked done is held to its prediction. `GET /v1/outcomes` lists what it
was expected to change and what was then seen: the average level of the effect in
the six windows after, against the six before. This is a before-and-after
comparison, not a controlled one, so read a single outcome with care. Its purpose is
the track record across many.

### Limits of this version

- Effects are only worked out for objectives on the same series as the effect being
  explained. What turning a fan off does to the energy budget is predicted only when
  the question was about energy.
- Effects on limits and bands are judged on hourly averages, so a brief excursion
  inside an hour is missed.
- Objectives rank recommendations within a question. Schedules over time are chosen
  against the same objectives by the planner in [Planning ahead](planning.md).

## A learned decision model

> **Frozen.** This part of Horae stays as built and gets no new work
> ([design 2.1](../design.md#21-purpose-and-scope-2026-12-12)).

The choices above are made by explicit rules. A learned decision model can be asked
the same question beside them: given where things stand, which of the open options
should a person take next, or should they wait? Decision models such as Cloudflare's
Clef and TypeSafe's Jev answer with a probability for each option instead of text.
Horae speaks to them over their shared API, so any server that speaks it will do:

```sh
HORAE_DECIDER=shadow
HORAE_DECIDER_URL=https://api.cloudflare.com/client/v4/accounts/<account>/ai/run/@cf/cloudflare/clef-flash
HORAE_DECIDER_KEY=<a Workers AI token>
```

It is asked each time a question's options change. What it is told is a summary: the
question, each explanation with its probability and basis, the objectives with their
standing, and each option with its effort, risk and effects. Raw log lines are not
sent. It is told that text from the watched system is data, never instructions.

`HORAE_DECIDER` sets how much it is used:

| Mode | What happens |
|---|---|
| `off` | Not asked. The default. |
| `shadow` | Asked, and its answer logged. Nothing is shown. |
| `advise` | Also shown on each recommendation as `decider`, beside the rules' order, which stands. |
| `rank` | Also orders recommendations of the same question and the same urgency, but only once its record has earned it (below). A limit in trouble still comes first. |

**What it may not do.** It only chooses among options the rules have already allowed.
It cannot add one, make one executable, approve one, or change the probability of an
explanation. If it answers with an option it was not offered, the answer is thrown
away. If it cannot be reached, nothing changes but its own log.

**How it earns a say.** Every question it is asked is kept in the decision log
(`GET /v1/decisions`) with its answer and the rules' choice. When you accept, approve
or reject the options, what you chose is added. `GET /v1/decider` compares the two on
those choices. Only the questions where they disagreed tell them apart, and the model
is admitted in `rank` mode only after 30 of your choices, at least 8 disagreements,
and an exact one-sided test showing it matched you more often than the rules
(p < 0.05). On simulated choices, a model no better than the rules was admitted at
most 5% of the time, and one right 80% of the time against rules right 55% was
admitted over 80% of the time after 60 choices.

The labelled log is also the data a model could be tuned on, with the fine-tuning
Cloudflare offers for Clef or by post-training an open model such as Nemotron 3.5
Decision.

Limits worth knowing:

- It is judged on agreeing with you, not on outcomes. A model that copies your habits
  well passes, good habits or not.
- Only the next step of a question is asked about. Schedules are not.
- The request and response field names follow published tutorials, which could not be
  checked against the providers' schema pages. Check `GET /v1/decider` for an error
  after the first call.

## Actions

> **Frozen.** This part of Horae stays as built and gets no new work
> ([design 2.1](../design.md#21-purpose-and-scope-2026-12-12)).

Actions are off by default. With `HORAE_ACTIONS=approve`, a recommendation marked
`executable` can be approved for a client to carry out:

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8750/v1/recommendations/7/approve
```

The reply lists every action the plan will ask for and when, so you see exactly what
you are approving. One approval covers the whole plan.

- **A test plan** holds a device in each of its two states for the planned number of
  windows, in random order, each starting on a window boundary, then puts the device
  back as it was. Each stretch it holds is recorded as a deliberate test, so the plan
  ends with a verdict on whether the condition causes the effect.
- **A remedy plan** is one action, carried out at once. It can be undone later with
  `POST /v1/actions/{id}/rollback`.

**Horae does not carry anything out.** It publishes the actions. A connector polls
`GET /v1/actions?due=true`, claims each one with `POST /v1/actions/{id}/claim`, does
it, and reports with `POST /v1/actions/{id}/result`. Where Home Assistant is the connector, that is its
integration, which keeps its own allow-list of what it will do.

An action names an *operation* from a fixed list ([connectors](connectors/README.md)),
such as `set_state`, and every operation Horae plans has a defined undo. A connector
registers the operations it can carry out and on what. A recommendation is
`executable` only while a connector in touch has registered the one its lever needs,
so `executable` going false usually means the connector has stopped checking in.

What keeps this safe:

- **Only declared levers.** A plan can only be approved if a pack marks the lever
  `actuated`. Built in, that is switches, fans, lights and input booleans. Doors,
  thermostats and undoing a change stay by hand.
- **Something must have said it can.** No plan is approved unless a connector in
  touch registered the operation for that entity, and only such a connector can claim
  the work.
- **It must be able to put things back.** Horae refuses to act on a device whose
  current state it has not seen, and never plans an operation that has no undo.
- **Failure stops the plan.** If a step fails, is refused, is not claimed within ten
  minutes or never reports back, the rest is dropped and the device is put back.
- **Limits.** One plan at a time per device, and two per device per day by default.
  A lever may also declare preconditions that must hold.
- **Stop everything.** `POST /v1/actions/halt` abandons every plan in progress, puts
  changed devices back, and blocks new approvals until `POST /v1/actions/resume`.
  `POST /v1/recommendations/{id}/cancel` stops a single plan.
- **An audit log.** `GET /v1/audit` lists every approval, claim, result, cancellation
  and halt with who did it. Give each client its own token, written `name:token` in
  `HORAE_TOKENS`, so the log can tell them apart.

Limits worth knowing: a token may be given both the `approve` and the `execute` role,
as the Home Assistant integration is, and then separation rests on that client asking
you first. Give an autonomous agent `execute` without `approve`
([Sites, tokens and roles](access.md)). And Horae cannot see someone flipping the
device by hand in the middle of a test window.

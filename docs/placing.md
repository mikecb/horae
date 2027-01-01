# Placing

How Horae works out what each signal is and how it is expected to behave. Back to the [README](../README.md).

This is step 1 of the ecosystem model ([design](../design.md), 4.10). It places
signals and reports what it found. By default it changes nothing else.

## What a role is

Every series gets one role: the behaviour it is expected to keep, and on what basis.

| Behaviour | It says |
|---|---|
| `envelope` | The signal stays inside a range |
| `drain`, `fill` | It moves one way, and now and then jumps back: a battery, a disk, a meter, an uptime |
| `rhythm`, `heartbeat`, `follows`, `balance`, `never` | The other behaviours of the design. A person can assert them; nothing detects them yet. Silence is looked for in every series whatever its role ([heartbeats](heartbeats.md)) |
| `none` | It was looked at, and is part of no behaviour |
| `unplaced` | Nothing accounts for it yet |

`none` is a finding and `unplaced` is a gap. The number unplaced is reported, so
that a blind spot can be seen.

| Basis | Who said so |
|---|---|
| `declared` | A pack, for a class of signal: by unit, by the entity's kind, or by the shape of its id |
| `learned` | The shape of the signal's own history |
| `proposed` | The LLM, for a signal nothing else accounted for, where the history does not contradict it |
| `asserted` | A person. It outranks the others and stays until withdrawn |

A role is *provisional* until a person asserts it, or a pack and the history agree.

## How a series is placed

A pass runs two minutes after Horae starts and every six hours after. For each
series with data in the last `HORAE_HISTORY_DAYS`:

1. **Identify.** A `reading:<entity>` series is tied to the entity a connector
   declared, with its kind and its Nomos system if it has one. One whose entity no
   connector declared is counted as unidentified.
2. **Classify.** The first pack behaviour that fits is the candidate. The history,
   read hour by hour, is then tested for one shape: does it run one way?
   - A pack's word is taken unless the history contradicts it. A "meter" that goes
     up and down is not a meter. A signal a pack calls an envelope that only ever
     fills is a fill.
   - With no pack, a series that runs one way is a `drain` or a `fill`, learned.
   - Anything else is `unplaced`, with the shape that was seen: `constant`, `holds`
     (it changes less than once a day), `varies`, or `short`.
   - A `template:<id>` series is a count of log lines, and an envelope.

## What the LLM adds

Where an LLM is configured ([hypotheses](hypotheses.md#proposing-hypotheses)), Horae asks it
about the series still unplaced: one call every half hour while any wait, for up to
`HORAE_PLACE_LLM_BATCH` series at a time, so that explaining anomalies keeps most of
`HORAE_LLM_MAX_PER_HOUR`. It is told each series' id, name, unit, kind, source and
the summary of its history, and answers `envelope`, `drain`, `fill`, `none` or
`unknown` with a one-line reason. It is asked once per series.
With each batch it is shown the last few of its proposals that a pack, the history or
a person then judged (`earlier_decisions`, see the
[`agent-work` feed](feeds.md#agent-work)), so that a person's correction of one series
can inform what it says of the next.

The LLM proposes and the history decides, as far as there is a test:

- A proposed `drain` or `fill` is used only once the history passes the shape test.
  Until then the proposal is kept on the role (`proposed`, `proposed_why`) and tried
  again at every pass, without asking again.
- A proposed `envelope` is used unless the history runs one way.
- A proposed `none` is used on the LLM's word alone. There is no test for "an anomaly
  here would mean nothing" until the dependence model (design 4.10), so this is the
  one place a judgement stands unchecked. Every proposed role is provisional, its
  reason is in `note`, a pack or the history outranks it, and a person can overrule
  it. `GET /v1/roles?basis=proposed` lists them for review.

Set `HORAE_PLACE_LLM_BATCH=0` to never ask.

## Packs

A pack declares behaviours beside its levers:

```json
"behaviours": [
  {"id": "meter", "behaviour": "fill", "match": {"unit": ["Wh", "kWh"]},
   "says": "A meter counts up, and goes back only when it is reset."}
]
```

`match` may give `unit`, `entity` (patterns for the id) and `entity_kind`. Every
field given must hold. The first behaviour that fits wins, in the order the packs
are read.

## The shape test

A series runs one way if, of its hour-to-hour changes that are not resets, at
least 90% go the same way, and there are at least 20 of them. A reset is a change
the other way of at least five typical steps, and there may be at most one for
every four steps.

The test is strict on purpose. On synthetic data it recovers batteries that
recharge, tanks that are emptied, meters and uptimes (all of 1,200), and calls none
of 4,500 series that do not run one way a drain or a fill: random walks, drifting
walks, daily cycles, two-level switching, autoregressions, counts that step either
way, rounded noise, bursts, and a slow ramp under noise. That bounds its
false-positive rate under 0.1% on those kinds. The cost is that a one-way signal
with jitter as large as its step is not recognized. It is left unplaced for a pack
or a person to name.

## What changes, by mode

`HORAE_PLACING` is `off`, `shadow` (the default) or `on`.

- `shadow`: roles are kept and shown, and every anomaly carries the `behaviour` of
  its series. Detection and investigation are unchanged.
- `on`: an anomaly is investigated without being asked only if its series is an
  envelope, or has not been looked at yet. The one detector there is tests an
  envelope, so an anomaly on a battery or a meter says little, and one on a series
  nobody can account for raises no question. The anomaly is still recorded, and
  `POST /v1/anomalies/{id}/investigate` still works.
- `off`: no pass runs.

`GET /v1/placing` says what `on` would change before you turn it on: how many of the
recent anomalies, and of the open questions, are on series it would hold back.

```sh
curl -H "Authorization: Bearer $TOKEN" http://localhost:8750/v1/placing
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8750/v1/roles?behaviour=unplaced'
```

## Saying what a signal is

```sh
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"behaviour": "none", "note": "a market index, nothing we run"}' \
  http://localhost:8750/v1/roles/reading:sensor.share_index
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  http://localhost:8750/v1/roles/reading:sensor.share_index
```

To mark many at once, give patterns for the series or entity ids. Every series
already placed that fits is set, and the roles set come back:

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"match": ["sensor.*_treasury_yield", "sensor.vix_*"], "behaviour": "none", "note": "markets"}' \
  http://localhost:8750/v1/roles
```

All three need the `approve` role and are written in the audit log. An agent can read
roles and cannot set one.

## Not built yet

Detectors for rhythm, follows, balance and "never" (drains and fills are judged in
[rates](rates.md) and silence in [heartbeats](heartbeats.md), step 2);
tying a signal to a Nomos item and what depends on it
(step 4); and the agents outside the core that propose and check placements across
the platform. The LLM step above is the part of that work Horae can do alone.

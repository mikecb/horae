# Hypotheses

How Horae weighs candidate causes for an effect, and where the candidates come from. Back to the [README](../README.md).

## Asking what causes an effect

A *rival set* is one effect to explain and the hypotheses competing to explain it.
Each hypothesis claims the effect behaves differently when some condition holds.

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' -d '{
  "title": "Why does the hallway get cold?",
  "effect": {"kind": "series", "series": "reading:sensor.hall_temperature"},
  "hypotheses": [{
    "title": "The back door is open",
    "condition": {"kind": "state", "entity": "binary_sensor.back_door", "state": "on"},
    "direction": "decreases"
  }]
}' http://localhost:8750/v1/rival-sets
```

The reply gives each rival a probability, most likely first, with the evidence
behind it. Open sets are re-tested every hour as data arrives,
one at a time, so that events arriving meanwhile wait for one set and not for all of them.

Effects and conditions are built from the same signals:

| Signal | Meaning |
|---|---|
| `series` | A reading series or a log template's count (effects only). |
| `exceeds` | A reading series is above or below a limit. |
| `anomaly` | An anomaly is recorded on a series or entity. |
| `state` | An entity is in a given state. |
| `event` | A matching event occurred, such as a change or a log template. |
| `after` | Everything from a moment onward: a change point (conditions only). |
| `calendar` | The calendar or the sun: months, weekdays, hours, day length or whether the sun is up (conditions only). |

A hypothesis may also give a lag (the effect follows the condition by up to so many
seconds) and a direction.

### Causes outside the system

Many causes are not anything a system records: the birds sing more in spring, the
heating works harder on short days, the office is empty at weekends. A `calendar`
condition names such a cause. Every field given must hold at once:

| Field | Holds when |
|---|---|
| `months` | The local month is one of these, 1 for January to 12 for December. |
| `weekdays` | The local day is one of these, 0 for Monday to 6 for Sunday. |
| `hour_from`, `hour_to` | The local hour is in this span, the end not included. It may wrap past midnight: 22 to 6 is the night. |
| `daylight_above`, `daylight_below` | The day, sunrise to sunset, is longer or shorter than this many hours. Needs `HORAE_LATITUDE`. |
| `sun` | The sun is `up` or `down`. Needs `HORAE_LATITUDE` and `HORAE_LONGITUDE`. |

```json
{"title": "Long days", "condition": {"kind": "calendar", "daylight_above": 13}, "direction": "increases"}
```

Local means the site's time zone, `HORAE_TIMEZONE` (the machine's own zone if unset). A condition on day length or the
sun is refused until the site's location is set ([configuration](configuration.md)).

Two limits follow from what history can show:

- **Hours alone are the time of day.** Windows are compared within the same part of
  the day, so a condition on the hour and nothing else is reported as untestable. Pair
  it with something that varies within the part of the day, such as a weekday.
- **A season is judged only once it has come back.** One spring looks exactly like any
  slow drift that happened to run through the spring. A condition that changed fewer
  than 16 times in the tested range is never called supported or refuted: it stays at
  `testing`, its probability is still shown, and its evidence says `too_slow` with how
  often it changed. A weekday changes often enough within weeks. This hold applies to
  every condition except `after`, which claims a single change by definition.
- **A season alone cannot be told from any other yearly cycle.** Windows of whole days
  are compared within the same month of the year (below), so a condition on months or
  day length alone is reported there as untestable: watching cannot tell "in spring"
  from anything else that rises and falls once a year. Its probability is still shown.

Like every observational result, a calendar cause can only ever be called associated.
Nobody can hold the season fixed to test it, so no test is recommended for one.

How to read the results:

- **Two rivals are always present.** *Coincidence* says the effect is unrelated to any
  listed cause. *A cause that has not been proposed* says the effect comes and goes
  for a reason nobody has listed. If your hypotheses explain the effect poorly, one of
  these wins.
- **Causes are not exclusive.** Two conditions can both drive an effect, so Horae
  also weighs each pair of causes together. A cause's probability is the chance it is
  among the real causes, and these do not add up to one. The evidence lists the
  best-fitting combinations under `models`.
- **Two hypotheses can describe one cause.** "The fan is on" and "the fan is off" are
  the same claim from two sides. The one that fits more sharply takes the probability,
  and the other is marked `overshadowed` in the evidence and left at `testing`. It is
  not called refuted, because by itself it explains the effect.
- **Supported means associated, not proven.** All evidence so far comes from watching,
  which every result marks as `observational`. Only a deliberate test can show cause.
- **Time of day is controlled for.** Windows are compared only with others in the same
  part of the day, so a condition that merely follows the clock cannot take credit
  for a daily rhythm. One that only ever varies with the clock is reported as
  untestable. Windows of whole days are compared within the same month of the year
  instead (`stratified_by` says which), for the same reason with yearly rhythms.
- **Supported needs repetition.** A hypothesis is only marked supported at 90%
  probability and after its condition held in at least three windows with the effect.
  A single coincidence in time stays at `testing`, however well it fits.
- **A hypothesis cannot be edited** after it is registered, so what it predicts is
  fixed before it is tested. Pass `discovered_from` to keep the data that suggested a
  hypothesis out of the test.
- **`anomaly` signals only see recorded anomalies.** For history, run a replay with
  `--record` first.

In simulation, an effect that drifted slowly for reasons of its own (a random walk in
its daily level) made a condition that does nothing and changed once in 240 days look
supported in 44% to 69% of cases. With the hold on slow conditions, no case of a
condition that switched 15 to 33 times, nor any slower one, exceeded 5% (measured in
`tests/test_calendar.py`).

In simulation, with three unrelated but persistent conditions offered as causes of an
effect with a daily rhythm, a false cause reached 90% in at most 1% of cases for
readings and on/off effects, and in up to 3% for counts with strong hidden
autocorrelation. A real cause of moderate size was found in 61% to 99% of cases,
least often when the effect was itself strongly autocorrelated.

### Over years

A rival set whose `window_seconds` is a whole number of days is tested on the
[daily summaries](history.md), so `since` can reach back as far as they go, years if
the site has them. Its evidence says `"resolution": "daily"`. Days are the site's
local days, and only days already summarized are used.

On days, a condition is held if it held at some point that day, as it is on finer
windows. What daily summaries do not keep is refused when the hypothesis is added,
with the reason:

- a calendar condition on hours of the day or on the sun;
- an event condition other than a log template alone (`template_id`);
- a limit (`exceeds`) on a log template's count, and, as the effect, a reading
  crossing a limit: when it began is not kept. Test the reading itself (`series`)
  instead.

Lags are counted in whole days: a lag of up to a few hours reaches back to the day
before.

A hypothesis about an entity that has since been renamed reads its history under the
new name ([aliases](history.md#renamed-entities)).

## How a question ends

A question opened for an anomaly is given an outcome (explained, expected,
coincidence or unanswerable) once its evidence allows one, and with
`HORAE_SETTLING=on` is closed. See [settling](settling.md).

## Proposing hypotheses

When a live anomaly opens, Horae starts a rival set for the affected series and fills
it with candidates. `POST /v1/anomalies/{id}/investigate` does the same on demand,
which is how to investigate an anomaly found by a recorded replay.

- **Statistical candidates** are things that happened in the two hours before: a
  change event, an entity changing state, an anomaly on another series. Each is
  weighted by how close it was in time and in the topology, so declaring relations
  between entities makes the proposals better. The eight heaviest are added.
- **LLM candidates** are added if a backend is configured. The model is shown the
  anomaly, nearby entities, recent state changes and events, and what is already
  proposed, and may suggest up to five more. It is given no tools.

Every candidate becomes an ordinary hypothesis and is tested like any other. Three
rules keep the search honest:

- **Priors shrink with the search.** The statistical candidates share one unit of
  prior between them, as do the LLM's. The more that are considered, the less each
  starts with.
- **The incident is not its own proof.** The lead-up to the anomaly and everything
  since is kept out of the tests, because that is the data the candidates were picked
  from. A candidate is judged on whether history shows the same pattern, and on data
  that arrives afterwards. A one-off cause therefore starts as untestable.
- **An LLM proposal must compile.** It is admitted only if it names a testable
  condition on a series or entity that exists, and is not the effect restated.
  Anything else is kept as a note on the rival set, with the reason.

### Suggesting a cause in words

A person who has an idea but not a condition for it can say it in words:

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' \
  -d '{"text": "the birds sing more once the days get long"}' \
  http://localhost:8750/v1/rival-sets/7/suggestions
```

The words are kept with the set's `notes` at once, with `"source": "user"`. If an LLM
backend is configured, it is asked in the background to write the idea down as up to
three testable hypotheses: readings of what was said, not ideas of its own. They are
registered in the person's name (`"source": "user"`), share one unit of prior as one
idea, and carry the person's words in their rationale. An idea that cannot be
expressed with what Horae observes comes back as a note saying what would have to be
measured. The LLM only writes the idea down: the test decides, as for every other
hypothesis. The route needs the `propose` role.

Text from logs and devices is passed to the model as data. Since the model has no
tools and its output is validated before use, the most a hostile log line can do is
add a poor hypothesis, which the test then weighs like any other.

### LLM backends

| `HORAE_LLM_BACKEND` | Uses | Needs |
|---|---|---|
| `claude-code` | Claude on your subscription, through the Claude Code CLI run headless with all tools off. | The `claude` command, and a login. For a service, run `claude setup-token` once and set `CLAUDE_CODE_OAUTH_TOKEN`. |
| `anthropic` | Claude through the Anthropic API. Defaults to `claude-opus-5-5`. | `pip install '.[anthropic]'` and `ANTHROPIC_API_KEY`. |
| `ollama` | A local model. | `HORAE_LLM_MODEL` and `HORAE_OLLAMA_URL`. The model must support structured output. |

With `claude-code`, Horae removes `ANTHROPIC_API_KEY` from the CLI's environment, so
the subscription is used even if a key is set. With `anthropic`, a request the model
declines on safety grounds is retried on the API's default fallback model. Calls are
capped at `HORAE_LLM_MAX_PER_HOUR`; `GET /v1/health` reports the count and last error.

Every call is kept: its role, how it ended, the backend and model, a digest of its
instructions and the tokens the provider reported. Horae publishes them, with what
came of each call, as the [`agent-work` feed](feeds.md#agent-work). Before the model
proposes causes it is also shown how the last few hypotheses it proposed for the site
fared when tested (`earlier_decisions`). They are there to show what kind of cause
holds up at this site. They are not evidence about the anomaly, and the tests still
decide.

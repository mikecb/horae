# Heartbeats

How Horae notices that a signal which reports as a rule has gone quiet. Back to the [README](../README.md).

This is the second detector of step 2 of the ecosystem model ([design](../design.md),
4.10). The forecast cannot see a signal that stops: the last value is carried forward
for six hours and then the series is simply missing, and nothing says so. A part that
has stopped reporting is often the first sign that it has stopped working.

It is a report. It opens no anomaly and raises no question yet.

## What is worked out

No one has to say how often a series should report. Its own history of gaps says how
long a silence is ordinary for it.

Every six hours, for each series, from its readings over `HORAE_HISTORY_DAYS`:

- **The gaps** between one reading and the next: the usual one (the median), the
  longest, and how far the upper tail of them reaches.
- **How long it may stay quiet** (`expected_within`), the larger of two estimates.
  Twice the longest gap seen. And the gap that the upper tail of the gaps says would
  be passed about three times in a thousand weeks, capped at five times the longest
  gap. The second is for a series that reports in bursts, whose longest gap so far
  understates the next. It is never under ten minutes, and the time readings usually
  take to arrive is added.
- A series with under 30 gaps, or under 14 days between its first and last reading,
  is `learning` and is not judged. Two weeks means two weekends' quiet has been seen.

Every half hour, each series is judged again on its latest reading: `silent` if it
has been quiet for longer than `expected_within`, else `reporting`.

```sh
curl -H "Authorization: Bearer $TOKEN" http://localhost:8750/v1/heartbeats
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8750/v1/heartbeats?status=silent'
```

The silent come first, longest silent at the top. Gaps and silences are in seconds.
`since` is when a series came to its present status.

Every series is judged, whatever it is [placed](placing.md) as, except one placed as
`none`: if a change in it says nothing, neither does its silence. Readings sent as
history are left out, since they say nothing of how the series reports live.

## How far to trust it

Measured on synthetic series that keep reporting, learned over four weeks and then
watched for a week. `tests/test_heartbeat.py` holds each of these to a slightly
looser bound:

| How the series reports | Called silent in the week | A silence must last, in usual gaps |
|---|---|---|
| At random, a minute to two hours apart | 0 of 1,000 | about 29 |
| On a timer, one reading in twenty lost | 0 of 1,000 | about 8 |
| Quiet every night | 0 of 1,000 | about 230 (twice its longest night) |
| Quiet at weekends | 0 of 1,000 | about 290 (four days) |
| In bursts (gaps spread over three orders of magnitude) | 10 of 1,000, 1% | about 370 |

With two weeks of history and not four, the bursty series are wrongly called silent
in about 2.4% of weeks and the others still in none.

What it does not do:

- It is slow for anything that is quiet at times. A sensor that is quiet for
  eight hours every night is not called silent until it has been quiet for about
  sixteen, and one quiet at weekends not for four days, because nothing here knows
  the hour or the day. A timer is caught in a few of its periods.
- It checks every half hour, so a silence is noticed up to half an hour late.
- A series that reports only when its value changes, and whose value seldom does,
  has long gaps or too few to judge. Its silence is not found.
- When a silent series comes back, that silence becomes its longest gap and it is
  allowed twice as long next time, until the gap leaves the history window.
- A series silent for the whole history window drops out of the report.
- It does not say why. One part going quiet and everything behind a hub going quiet
  look the same here, series by series.

## Not built yet

Opening an anomaly for a silence, grouping silences that share a cause through the
parts they depend on (step 4; anomalies are [grouped](grouping.md), silences not yet), a pack saying how often a class of part should
report, and the detectors for rhythm and "never".
